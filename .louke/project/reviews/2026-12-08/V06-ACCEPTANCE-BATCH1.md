# v0.6.0 手工验收第一批问题、需求变更与实施记录（供代码 Review）

> 日期：2026-12-08
> 基线提交：`main @ c929d7545be06ed8c80309db25ec6d2d99fde45b`（PR #3 / `v0.6.0`）
> 验收机器：`quantide@mini-two.local`（macOS 15.1 ARM64，全新安装）
> 当前代码状态：全部改动位于本地 `/Users/openclaw/workspace/millionaire` 工作区（尚未提交/推送，待人工复验及跨 Agent Code Review 后统一收口）

---

## 一、原始验收反馈与最终确认结论

用户于 2026-12-08 在 `mini-two` 执行 `v0.6.0` 全新安装手工验收后，提出 7 项问题，并经澄清后形成以下最终要求（含缺陷修复与新增需求）：

| 编号 | 类型 | 用户发现的问题 / 新增需求 | 最终确认结论与处理状态 |
| :--- | :--- | :--- | :--- |
| **#1** | Bug | 向导页面浏览器标题显示 `FastHTML page`，应改为 `Millionaire - 匡醍量化`。 | **已修复**：`BaseLayout.render()` 返回顶层元组 `(Title, Container)` 以便 FastHTML 提升至 `<head>`，并为 `init_wizard_app` 设置默认 `title`，覆盖所有向导路径。 |
| **#2** | 非代码缺陷 | 第 4 步填写 `https://opencode.ai/zen/go` 拉取模型报 404。 | **已确认不改代码**：实测 `https://opencode.ai/zen/go/models` 返回 404 HTML，`https://opencode.ai/zen/go/v1/models` 返回 200 JSON，属用户漏填 `/v1`，保持现有实现不变。 |
| **#3** | 文案/UX 变更 | 第 5 步 `本地观测：今日尚无 BaoStock 请求记录...` 对普通用户难以理解。 | **已修改**：向导第 5 步替换为指定文案：`30分钟线由 BaoStock 提供，在请求时可能受限额影响，建议保持默认以便快速演示；后续可在系统设置中打开`。系统设置页保留「本地观测」运维诊断。 |
| **#4a** | 信息架构重构 | 第 5 步将数据源配置、系统级数据起始日、首次下载范围三类信息混排，不易理解。 | **已重构**：拆分为「1. 数据源配置（Tushare 选配，强烈推荐）」、「2. 首次下载范围」以及折叠的「高级设置：系统数据起始日」。 |
| **#4b** | 默认值统一 | 首次下载时长默认显示 3 年（与 tooltip 的“默认 1 年”矛盾），且未明确日线与 30 分钟线的默认时长。 | **已统一**：首次下载时长统一默认为 **1 年**（无论日线还是 30 分钟线），消除 `AppState`（原为 3）与向导提示（原为 1）的不一致。 |
| **#4c / #5** | **新增核心需求** | Tushare 改为**选配**（去掉冗余数据源下拉框）：不配时自动使用免配置的内置 BaoStock，并提示缺少历史涨跌停等数据；配置 Token 后 Tushare 自动成为主要数据源。同时新增**可更新的「数据源差异」文档**，在向导第 5 步与系统设置→数据源页均可读取。 | **已实现**：新增打包资源文档 `quantide/resources/docs/data-source-comparison.md` 与渲染弹窗组件，向导与系统设置两处共享同一可更新源文件；并补上 Tushare Pro 官网链接（#4d）。 |
| **#6** | **新增核心需求** | 第 7 步未检测 30 分钟线；要求实现 **Tushare 30 分钟抓取（`stk_mins`）**，一旦用户配置 Tushare 即需检测 30 分钟权限；若无权限则由多源聚合器自动路由到 BaoStock 并给出提示。 | **已实现**：新增 `tushare_minute.py`（`pro.stk_mins`），在 `data_source_access.py` 增加 `stk_mins` 与 `baostock_minute30` 样本探测，并在第 7 步检测表中展示。 |
| **#7** | **新增功能（决定 D）** | 默认选「仅示例标的」后，未来如何在系统设置中开启同步全部沪深 30 分钟标的？会不会有数据冲突？ | **已核实并补齐入口**：存储层按 `(date, asset)` 去重、`MinuteBackfill` 按单标的增量续传，无数据冲突；在「系统设置 → 数据源」新增「30 分钟线同步范围」配置及「立即后台补齐全部沪深 30 分钟线」按钮。 |
| **附加** | **架构收口要求** | **多源数据聚合方案必须做扎实，作为 Millionaire 内部唯一的数据提供者**（不能把协调逻辑散落在向导中）。 | **已收口**：`get_data_fetcher()` 默认返回动态路由的 `MultiSourceDataFetcher(dynamic=True)`，消除 `data_sync.py` 与 `minute_backfill.py` 对单一源的硬编码。 |
| **附加** | 顺带发现的 Bug | 1) `GET /init-wizard/step/{step}` 原代码也会执行 `POST` 保存与外网数据源探测；2) `scripts/build_installer.py` 本地有 `.pyc` 时 `verify_wheel_source` 误报 `KeyError`。 | **已修复**：1) `handle_step` 仅在非 `GET` 且 `nav != "prev"` 时执行保存与探测；2) `verify_wheel_source` 纳入 `quantide/resources` 并跳过 `__pycache__`/`.pyc`。 |
| **附加-2** | 复验微调 | 1) 第 5 步「查看 数据源差异」后因块级弹窗宿主 `Div` 折行并多出句号；2) 首次下载范围文案需将日线与 30 分钟线说明彻底解耦，且若 Tushare 已带 30 分钟权限则不显示 BaoStock 提示；3) 向导同步进度弹窗、完成页与系统设置页平时无条件展示「本地观测：今日已用 N 次…45000 次…」冗余免责文案，且配置 Tushare 同步日线时展示 BaoStock 计数易造成误解。 | **已修复**：1) 去掉多余句号并将弹窗宿主改为行内 `Span`；2) 日线范围说明仅写日线，30 分钟选项自说明「最近 1 年」，已验证 `stk_mins` 权限的 Tushare 账户隐藏 BaoStock 提示；3) 新增 `throttle_diagnostic_text()`，向导进度弹窗、完成页及系统设置页**仅当实际发生 BaoStock 限流冻结（`blocked_until` 生效）时**才展示限流诊断信息，正常同步时一律隐藏。 |
| **附加-3** | 实机 Bug 修复 | 1) 交易日 15:47 初始化同步时 `wizard_sync.py` 用 `calendar.last_trade_date()` 包含当天，而 Tushare `daily_basic` 尚未入库导致 12 月 6 个交易日里当天返回空数据整次失败，且报错未列具体失败日期；2) Tushare 未购买分钟权限账号的 `stk_mins` 存在每日 2 次试用，单次探活误判为正式权限，批量拉 30m 触及每日试用上限后可能中断；用户要求对 30 分钟权限做更严格探测（加大至已知免费可用量的 10 倍次数和频次）。 | **已修复**：1) 新增 `daily_sync_ready_time()` / `published_history_end()` 读取定时任务 `daily_bars_sync` 的排程时间（`17:35`），该时刻前初始化截止到上一交易日，当天由随后的定时任务自动补齐；`daily_basic` 报错增加具体月份与失败日期；2) `data_source_access.py` 对 `stk_mins` 改为 **20 次（10× 每日 2 次免费试用额度）、5 并发高频探测**（首查通过后并发打满剩余 19 次，变化 `end_date` 防缓存，遇试用/限频/权限拒绝立即短路并标为 `denied` 且自动探测 BaoStock 兜底）；同时 `MultiSourceDataFetcher` 保留 `["tushare", "baostock"]` 运行时兜底。 |
| **附加-4** | 新手体验修复 | 初始化默认同步最近 1 年日线后，进入系统直接运行示例策略「双均线择时」，因回测/优化/消融表单将默认开始日期硬编码为 `2024-01-01`、结束日期硬编码为当天，导致开箱即报 `missing_window:bars:1d[SZ]` 且把底层 CLI 命令直接吐给新手；并进一步要求回测前检测本地数据范围，不满足时询问用户是否按本地范围回测，同意后自动修改范围并立即回测。 | **已修复**：1) 在 `data_coverage.py` 新增 `default_backtest_date_window(interval)` 与 `check_local_backtest_range()`，自动读取本地已入库的 `daily_bars`（30m 策略叠加 `get_minute_bars_store()` 交集，若无分钟数据则不误判）真实起止日期作为回测、参数优化、消融对比表单默认值，并在回测表单下方标注本地可用区间与补齐入口；2) `strategy.py::run_backtest` 在启动回测前先调用 `maybe_backtest_range_confirm_modal()` 检测本地范围，若所选区间越界则弹出确认框，用户点击「按本地范围回测（start ～ end）」后通过 HTMX 保留原表单全部参数并自动改用本地有效范围直接发起回测，同时提供「去补齐历史数据」直达链接；3) `strategy_backtest_config.py::build_backtest_error_modal` 对 `DatasetNotReady` / `DataCoverageError` 渲染清晰中文引导与折叠技术详情，`data_market.py::_UpdateTab` 支持 URL 参数预填 `start_date`/`end_date`。 |

---

## 二、已确认的架构与产品契约（Review 核对基准）

以下约束为用户明确拍板，代码 Review 请逐条对照核验：

1. **多源数据聚合唯一入口（`quantide/data/fetchers/multi.py` + `registry.py`）**
   - `get_data_fetcher()`（无显式名称参数）一律返回 `MultiSourceDataFetcher(dynamic=True)`；传入显式名称（`"tushare"` / `"baostock"` / `"tencent"`）返回对应底层适配器。
   - **未配置 Tushare Token**（或 `data_source == "baostock"`）：
     - `calendar`、`stock_list`、`daily_bars`、`adjust_factor`、`st_info`、`minute_bars` 路由至 `["baostock"]`；
     - `limit_price`、`daily_basic`、`index_bars`、`index_weights` 路由至 `[]`（`supports_dataset()` 返回 `False`，不静默回退到腾讯爬虫）。
   - **已配置 Tushare Token**：
     - 核心日频（`calendar`、`stock_list`、`daily_bars`、`adjust_factor`、`limit_price`、`st_info`、`daily_basic`、`index_bars`、`index_weights`）严格只走 `["tushare"]`——**禁止在 Tushare 日线报错或 Token 无效时静默降级到 BaoStock**，防止同库混入不同口径数据。
     - `minute_bars`：
       - 若权限缓存确认 `stk_mins` 无权限 → `["baostock"]`（支持 SH/SZ）；
       - 若权限缓存确认 `stk_mins` 可用或尚无缓存 → 优先 `tushare` 并保留 `baostock` 兜底（`["tushare", "baostock"]`）；运行时遇到 `PERMISSION_DENIED`、`QUOTA_EXHAUSTED` 或每日试用上限（`每天最多`/`每日`/`试用`）时自动切到 BaoStock 并置会话级标记，遇到 `AUTH_ERROR` 立即报错不掩盖无效 Token，遇到 `BaostockThrottledError` 原样上抛。
   - `MinuteBackfill`（`quantide/service/minute_backfill.py`）不再直接实例化 `BaostockMinuteFetcher`，全程经由 `get_data_fetcher()` 取数、查停牌、解析覆盖市场并在 `finally` 关闭会话。

2. **Tushare 30 分钟抓取契约（`quantide/data/fetchers/tushare_minute.py`）**
   - 调用 `pro.stk_mins(ts_code, freq=f"{period}min", start_date, end_date)`，支持 `5/15/30/60`。
   - 按周期切分日期窗（30 分钟按 365 自然日分段），规避 Tushare 单次 8000 行截断上限。
   - 口径归一化：`trade_time` → `date`（`datetime64[ms]`），`vol`（股）`/ 100` → `volume`（手），`amount`（元）`/ 1000` → `amount`（千元），去重排序并复用限频重试。
   - 停牌校验（`fetch_tushare_trading_status`）：优先基于本地已完整同步的日线推断停牌日，若本地日线未覆盖再回退 `pro.suspend_d`。

3. **可更新的「数据源差异」文档（`quantide/resources/docs/data-source-comparison.md`）**
   - 随 Python wheel 打包分发，离线环境与原生安装包中均可读取。
   - 向导第 5 步（`GET /init-wizard/data-source-comparison`）与「系统设置 → 数据源」（`GET /system/datasource/comparison`）共用组件 `quantide/web/components/data_source_comparison.py`，每次请求动态读取该 Markdown 文件并转为 FastHTML 节点（无外部 `markdown` 运行时依赖、无 `NotStr` 原始 HTML 注入风险）。

4. **权限与连通性检测（`quantide/service/data_source_access.py`）**
   - 配置 Tushare 时探测原有 9 个日频必需接口 + `rt_k` / `rt_min` + 新增 `stk_mins`（可选，不阻塞 `history_ready`）。
   - `stk_mins` 采用高频突发探测（`STK_MINS_PROBE_CALLS = 20`，即已知每日 2 次免费试用额度的 10 倍，`STK_MINS_PROBE_CONCURRENCY = 5`，每次变化 `end_date` 避免缓存）：若首查失败直接返回；若首查通过则并发探测剩余 19 次，遇 `denied`/`rate_limited` 或每日试用上限关键词立即短路并判定 `status = "denied"`（`minute_ready = False`），防止仅具备试用次数的账号被误判为正式 30 分钟权限。
   - 若 `stk_mins` 未通过且用户开启了 30 分钟线（`minute30_mode != "none"`），真实探测场景自动补充 1 次 BaoStock 30 分钟样本连通性检查（`baostock_minute30`）；离线单测传入模拟 `ProbeClient` 时不擅自拨号外网 BaoStock。
   - 30 分钟权限单测全程使用离线模拟客户端，不依赖项目维护者的真实 Tushare 账户权限；`tests/live/test_tushare.py` 也不对 `stk_mins` 业务权限做强断言。
   - 未配置 Tushare 时探测 BaoStock 的 `trade_dates`、`stock_basic` 及 `baostock_minute30`。

5. **不改范围**
   - 第 4 步 AI 助手逻辑（`quantide/service/ai_protocol.py`、`quantide/service/ai_assistant.py`）未改动。

---

## 三、改动文件清单

### 新增文件
- `quantide/data/fetchers/tushare_minute.py` — Tushare `stk_mins` 历史分钟抓取与停牌证据
- `quantide/resources/__init__.py`、`quantide/resources/docs/__init__.py`
- `quantide/resources/docs/data-source-comparison.md` — 可更新的数据源差异与补齐说明文档
- `quantide/web/components/data_source_comparison.py` — 零依赖 Markdown→FastHTML 渲染与弹窗触发器、Tushare 官网链接共享组件
- `tests/unit/quantide/data/fetchers/test_tushare_minute_and_multi.py` — `stk_mins`、多源动态路由、权限探测单测
- `tests/unit/quantide/web/test_wizard_acceptance_fixes.py` — 向导标题、第 5 步重构、差异文档弹窗、系统设置全量 30m 入口单测

### 修改文件
- **数据层、多源聚合与定时/覆盖校验**：
  - `quantide/data/fetchers/budget.py`
  - `quantide/data/fetchers/multi.py`
  - `quantide/data/fetchers/registry.py`
  - `quantide/data/fetchers/tushare.py`
  - `quantide/data/fetchers/capabilities.py`
  - `quantide/data/models/calendar.py`
  - `quantide/data/models/daily_basic.py`
  - `quantide/service/baostock_usage.py`
  - `quantide/service/data_coverage.py`
  - `quantide/service/data_source_access.py`
  - `quantide/service/data_sync.py`
  - `quantide/service/local_market_rules.py`
  - `quantide/service/maintenance.py`
  - `quantide/service/minute30_plan.py`
  - `quantide/service/minute_backfill.py`
  - `quantide/service/minute_gaps.py`
- **向导、配置模型、系统设置与回测/行情页面**：
  - `quantide/data/models/app_state.py`
  - `quantide/service/init_wizard.py`
  - `quantide/web/components/baostock_usage.py`
  - `quantide/web/layouts/base.py`
  - `quantide/web/pages/data_market.py`
  - `quantide/web/pages/init_wizard.py`
  - `quantide/web/pages/optimize.py`
  - `quantide/web/pages/strategy.py`
  - `quantide/web/pages/strategy_backtest_config.py`
  - `quantide/web/pages/strategy_backtest_views.py`
  - `quantide/web/pages/strategy_presets.py`
  - `quantide/web/pages/system/datasource.py`
  - `quantide/web/pages/system/jobs.py`
  - `quantide/web/pages/wizard_components.py`
  - `quantide/web/pages/wizard_data_views.py`
  - `quantide/web/pages/wizard_layout.py`
  - `quantide/web/pages/wizard_state.py`
  - `quantide/web/pages/wizard_step_views.py`
  - `quantide/web/pages/wizard_sync.py`
  - `quantide/web/static/init-wizard-progress.js`
- **构建脚本**：
  - `scripts/build_installer.py`
- **适配新契约的既有测试**：
  - `tests/init_access_support.py`
  - `tests/unit/quantide/data/fetchers/test_fetcher_port.py`
  - `tests/unit/quantide/service/test_baostock_usage.py`
  - `tests/unit/quantide/service/test_data_source_access.py`
  - `tests/unit/quantide/service/test_init_wizard.py`
  - `tests/unit/quantide/web/test_init_wizard.py`
  - `tests/unit/quantide/web/test_minute30_background_status.py`
  - `tests/unit/quantide/web/pages/test_baostock_usage_notice.py`
  - `tests/e2e/web/test_baostock_all_shsz_lifecycle.py`
  - `tests/e2e/web/test_baostock_usage_page.py`
  - `tests/e2e/web/test_init_wizard_flow.py`
  - `tests/e2e/web/test_init_wizard_data_sources.py`

---

## 四、建议 Code Review 重点关注点

1. **多源聚合器在全仓各调用点的一致性**：
   - 核查 `DailyBars`（启动时缓存 `get_data_fetcher()`）、`DataSyncService`、`maintenance.py`、`limit_price_refresher.py`、`MinuteBackfill` 在运行中动态切换（留空 → 填写 Tushare Token，或清空 Token）后是否都能即时生效且无陈旧缓存。
   - 核查 `MultiSourceDataFetcher` 在配置 Tushare 但日线出错时的错误传递路径，确认不会静默吞错或回退 BaoStock。
   - 核查 `MultiSourceDataFetcher.fetch_minute_bars` 的会话级 `_tushare_minute_denied_session` 状态重置时机及并发安全性。
2. **`tushare_minute.py` 的边界与真实接口口径**：
   - 核查 `stk_mins` 时间戳格式（是否始终为 bar 收盘时刻、与 `MinuteBarsStore` / `minute_coverage.py` 的 8 根/日校验是否完全对齐）、8000 行分段边界（如闰年或 5 分钟线高频场景）、空数据与停牌日区分。
3. **向导与系统设置交互一致性**：
   - 核查 `POST /system/datasource/sync-minute30-all` 的权限保护（是否已由 `system_datasource_app` 统一鉴权或需额外 `require_admin` 检查！建议 Review 重点确认）。
   - 核查系统设置清空/修改 Tushare Token 后，`data-source-check.json` 缓存指纹是否自动失效，以及定时任务 `maintenance.py` 是否能正确补齐之前未配 Tushare 时缺失的 `limit_price`/`daily_basic`/`index_bars`/`index_weights`。
4. **BaoStock 限流诊断与回测默认窗口边界**：
   - 核查 `baostock_usage.py::throttle_diagnostic_text()` 及 UI 三处入口（向导进度弹窗 + SSE、向导完成页、系统设置→数据源），确认仅当 `blocked_until` 生效时展示诊断信息，正常同步与文件损坏时均静默不报错且不泄露本地路径。
   - 核查 `data_coverage.py::default_backtest_date_window()` 在本地空库、单日数据、日线/30 分钟线区间不重叠等边界下的降级行为，以及 `strategy.py::_backtest_error_modal` 拼装 `/data/market?tab=update&start_date=...&end_date=...` 与 `data_market.py::_valid_iso_date` 对异常日期参数的过滤。
   - 核查 `data_source_access.py::_probe_tushare_minute_access` 的 20 次 / 5 并发突发探测：确认在模拟客户端与真实 `ts.pro_api` 下的线程安全、短路退出及对每日试用上限关键词的准确判定。
5. **全量测试与 CI 覆盖**：
   - 合并 PR 前建议跑一次全量 `tests/unit`、`mypy` 及三端 CI。

---

## 五、已执行验证与 `mini-two` 验收产物

- **自动化测试**：最新回归 167 passed, 0 failed（含 20 次高频 `stk_mins` 试用/正式探测、BaoStock 仅限流时展示诊断、回测前本地范围预检与确认调整并自动回测、向导与系统设置全链路 E2E）。
- **质量门禁**（`python -m scripts.check_quality`）：
  - `[lint-and-line-width] PASS`
  - `[cognitive-complexity] PASS`
  - `[duplication-and-size] PASS`
  - `[web-payload] PASS`
- **本地构建的 macOS ARM64 安装包（最终复验版）**：
  - 产物：`millionaire-0.6.0-macos-arm64.tar.gz`（170 MB）
  - SHA-256：`a3004f1eb04e42f84744c019ebf37faf5f7a812d3e6cd2c8b498db584a53ff1c`
- **`mini-two` 就地升级与实机校验（保留用户刚同步完成的 72 MB 行情数据）**：
  - `ai.quantide.millionaire`（PID `79066`）与 `ai.quantide.millionaire.controller`（PID `79077`）运行正常；
  - `GET /api/health` → `200 OK`（`app=0.6.0`, `business_ready=true`, `migration.state=CURRENT`）；
  - 实机运行时确认 `check_local_backtest_range`、`maybe_backtest_range_confirm_modal`、`throttle_diagnostic_text`、`STK_MINS_PROBE_CALLS = 20` 均已就位；
  - 原 v0.3.1 数据备份继续完好保留于 `/Users/quantide/millionaire-backup-20261208-v031/`。

---

## 六、已拍板、留待本次 Review 后的独立任务（不在本次改动范围内）

- **策略风洞契约与 Spec 澄清（将单开独立任务，并同步更新开发文档与用户文档）**：
  1. 风洞仅负责 S1–S5 合规性，**不再绑定**回测区间（`start`/`end`）、`data_hash`、运行时交易参数（本金/手续费/滑点）及普通数值型策略超参；
  2. **绑定外部/结构组件**：用户自定义策略源码 hash + 所用外部自定义因子源码 hash 集合 + 框架版本（切换/修改外部因子仍须重检）；
  3. **官方内置策略 + 全内置因子**随发版由 CI 保证合规，免本地风洞、开箱可转仿真；内置策略若挂载外部自定义因子仍须通过门禁；
  4. 修改回测区间、本金、手续费、普通超参或每日增量同步行情后，已通过风洞的自定义策略不再变为 `STALE`。

---

## 七、代码评审结论（2026-12-08）

**建议暂不合并。** 本次评审以 `c929d75` 为基线，范围包括未提交改动及未跟踪的新源码、测试。以下是对第一节实施声明的独立核验；第五节的实机记录保留为历史证据，不代表下列问题已经修复。第六节的策略风洞契约不在本次评审范围内。

### P1：合并前应修复

| 编号 | 触发条件与影响 | 修复及回归验收建议 |
| --- | --- | --- |
| R1 交易日历可能被清空 | `quantide/data/fetchers/multi.py:412` 捕获上游异常后，`fetch_calendar()` 返回空表。`quantide/data/models/calendar.py:251` 随后用空表替换内存和磁盘日历。一次凭据失效或网络故障就可能破坏原本可用的交易日历。 | 聚合器透传日历请求异常；`Calendar.update()` 替换前校验非空且有效。用已有日历分别模拟上游抛错和空响应，断言磁盘文件与内存交易日均未改变。 |
| R2 普通用户能启动全市场补齐 | `quantide/web/pages/system/datasource.py:308` 的新入口在保存全局范围、启动任务前没有管理员检查。外层 `quantide/web/auth/guard.py:36` 对该设置页只要求登录。 | 在产生副作用前调用 `require_admin(req)`。用普通登录用户验证返回 403、配置不变、任务未启动；保留管理员成功用例。 |
| R3 分钟数据缺口会被误记为停牌 | `quantide/data/fetchers/tushare_minute.py:190` 把市场当日有日线、但目标股票缺行解释为该股停牌。若该股分钟线也缺失，`quantide/service/minute_backfill.py:237` 会将这一推断持久化，后续不再补该日。 | 只有完整市场快照或明确的全天停牌证据才可豁免。增加“同日其他股票有数据、目标股票日线和分钟线均漏行”的用例，断言缺口保留、下次仍会重试。 |
| R4 每日试用上限与分块部分成功不能可靠兜底 | `quantide/data/fetchers/tushare_minute.py:118` 将上游提示脱敏为通用限频错误，但 `quantide/data/fetchers/multi.py:233` 依赖原文区分每日额度。另一路径中，前一分块成功、后一分块被拒时，`multi.py:584` 见非空表即返回；离线验证中 BaoStock 未被调用。回补最终拒绝提交。 | 脱敏及分钟级重试前识别每日额度，传递结构化错误；返回部分结果前处理兜底。用模拟上游驱动真实适配器直至回补提交，分别覆盖首块触顶、中途触顶和无效 Token 不降级。 |
| R5 全市场后台下载超过两分钟会被取消 | 设置页复用 `quantide/web/pages/wizard_sync.py:183` 的 120 秒等待。超时不只是停止页面观察：`quantide/service/sync_jobs.py:23` 会调用 `service.cancel()`，余下标的不会由此次任务继续处理。 | 将后台任务生命周期与页面等待分开。用短测试超时和可控的慢任务，验证页面停止等待后任务仍可继续并完成。 |
| R6 定时维护不遵守已保存的分钟线范围 | `quantide/service/maintenance.py:198` 对尾部缺口启用分钟线且不限制标的；`quantide/service/minute_backfill.py:71` 将空列表展开为所有支持的股票。因此保存“暂不下载”或“仅示例标的”后，下一次维护仍可能消耗全市场额度。 | 定时维护按已保存的 `minute30_mode` 构造 `include_minute` 和 `minute_assets`。分别验证 `none` 不抓分钟线、`example_pool` 不超出示例池、`all_shsz` 只选沪深。 |

### P2：其余验收偏差

| 编号 | 问题与位置 | 修复及回归验收建议 |
| --- | --- | --- |
| R7 “全部沪深”会选入北交所 | `quantide/service/minute_backfill.py:73` 只按主源支持的市场过滤；Tushare 支持 `BJ`，但用户只选了沪深。 | 下载范围取用户所选市场与源能力的交集。用同时含 `.SH`、`.SZ`、`.BJ` 的列表验证 Tushare 首选及降级路径。 |
| R8 未确认的分钟权限被缓存为拒绝 | `quantide/service/data_source_access.py:248` 只读 `minute_ready`，不区分明确拒绝、超时、空样本及未执行，也不检查报告年龄。离线验证中，`unavailable` 被读为 `False`，网络恢复后同一 Token 仍绕过 Tushare。 | 根据 `stk_mins` 检查项保留允许、拒绝、未知三态；过期或未确认时允许重试。覆盖临时故障恢复与更换 Token。 |
| R9 分钟行情缺列时抛 `AttributeError` | `quantide/data/fetchers/tushare_minute.py:70` 对标量默认值调用 `.fillna()`。离线已复现返回 OHLC、`vol` 但缺 `amount` 时崩溃。 | 明确缺列策略：需要该列则返回结构化字段错误，允许缺省则使用与数据同索引的 Series。增加缺 `vol`、缺 `amount` 的测试。 |

### 本次验证记录

| 检查 | 独立结果 |
| --- | --- |
| 三批定向测试（数据层、服务、Web 单测及相关向导 E2E） | **1,911 passed，6 failed**。三批分别为 189/5、160/1、1,562/0（通过/失败）。 |
| 失败测试的含义 | `tests/unit/quantide/service/test_data_sync_daily_basic.py:79` 等处仍模拟旧能力查询，导致 5 项用例跳过被测阶段；需注入支持 `daily_basic` 的测试聚合器，保留限频、权限和续传断言。`tests/unit/quantide/web/test_optimize_page.py:398` 仍断言已废弃的固定日期 `2024-01-01`；应使用可控的本地行情窗口验证非法预填回退。 |
| `mypy quantide` | **8 个错误，涉及 2 个文件**：`tushare_minute.py:67,72,73` 的可空列及标量处理；`data_source_access.py:198,222,431,440,471` 的可空 fetcher。 |
| 质量与打包 | `scripts.check_quality` 四项、`git diff --check` 和 `scripts.artifact_paths --check-layout` 通过。离线构建 wheel 并执行 `verify_wheel_source`，确认包含 `quantide/resources/docs/data-source-comparison.md`。 |

本次未运行全量单测、真实数据源、三端 CI 或原生安装器复验。建议先修复 P1 并补充上述回归用例，消除现有测试和类型检查失败，再执行完整合并门禁。

---

## 八、评审意见核验与修复闭环（2026-12-08）

经逐项对照源码与离线复现，第七节提出的 **全部 9 项意见（R1–R9）、6 项失败单测及 8 处 `mypy` 错误均准确成立，无误判**，现已全部修复并补齐独立回归测试（`tests/unit/quantide/service/test_v06_batch1_review_regressions.py`）：

| 编号 | 核验结论 | 修复位置与要点 |
| --- | --- | --- |
| **R1** | **成立（已修）** | `multi.py::fetch_calendar` 透传上游异常；`calendar.py::Calendar.update` 先转 Arrow 并校验 `table.column_names` 含 `date`/`is_open` 且 `len(day_frames) > 0` 后再替换内存与落盘。 |
| **R2** | **成立（已修）** | `system/datasource.py::sync_minute30_all` 在任何写配置与启动任务副作用前调用 `require_admin(req)`，非管理员直接返回 403。 |
| **R3** | **成立（已修）** | `tushare_minute.py` 移除基于日线缺行的停牌推断 `_suspended_dates_from_local_daily`，仅以 `pro.suspend_d` 显式全天停牌记录（过滤掉含 `suspend_timing` 的半日停牌）作为停牌证据。 |
| **R4** | **成立（已修）** | `budget.py` 将「每天最多/每日最多/per day/daily trial/试用次数」等归入 `QUOTA_EXHAUSTED`（避免 `call_with_rate_limit_retry` 误当分钟限频重试）；`tushare_minute.py` 保留结构化 `QUOTA_EXHAUSTED`；`multi.py::fetch_minute_bars` 在返回非空分块结果前先检查是否需降级 BaoStock，同时保持 `AUTH_ERROR` 绝不降级；顺带为 `_resolve_pro_client` 增加 `timeout=30` 且不再改写 SDK 全局 token。 |
| **R5** | **成立（已修）** | `wizard_sync.py` 拆分 `_drive_minute30_job` 独立后台任务，`observe_timeout` 仅结束页面阻塞等待（`asyncio.shield`），不再取消后台 `data_sync_service` 任务；系统设置入口 `start_minute30_background_sync` 传 `observe_timeout=None`。 |
| **R6** | **成立（已修）** | `maintenance.py::_build_backfill_sync_params` 按已保存的 `minute30_mode` 构造尾部维护的 `include_minute`/`minute_assets`/`minute_exchanges`（`none` 不抓、`example_pool` 限定示例池、`all_shsz` 限定 `SH/SZ`）。 |
| **R7** | **成立（已修）** | `minute30_plan.py`、`data_sync.py::SyncParams`、`minute_backfill.py::resolve_minute_assets` 增加 `minute_exchanges` 并在过滤标的时取用户所选市场与源能力的交集，确保「全部沪深」在 Tushare 主源及降级路径下均不选入北交所 `.BJ`。 |
| **R8** | **成立（已修）** | `data_source_access.py::cached_tushare_minute_permission` 增加 `CACHE_SECONDS` 过期校验，并按 `stk_mins` 检查项实现 `ok -> True`、`denied -> False`、`unavailable/unconfirmed/rate_limited/缺失 -> None` 三态，临时故障恢复或换 Token 时自动重试。 |
| **R9** | **成立（已修）** | `tushare_minute.py` 新增同索引 Series 辅助 `_numeric_column` 处理可选 `vol`/`amount`（缺列补 `0.0` Series 不再抛 `AttributeError`），缺少必需 OHLC 价格列时返回结构化 `INVALID_REQUEST` 错误。 |
| **既有单测 & mypy** | **成立（已修）** | 适配 `test_data_sync_daily_basic.py`（注入支持 `daily_basic` 的测试聚合器）、`test_optimize_page.py`（使用可控本地行情窗口验证非法 prefill 回退）、`test_data_sync_minute.py`（隔离环境 Tushare 配置）；消除 `tushare_minute.py` 与 `data_source_access.py` 全部 8 处 `mypy` 错误。 |

- **复验结果**：
  - `tests/unit/quantide/service/test_v06_batch1_review_regressions.py` + `test_data_sync_daily_basic.py` + `test_optimize_page.py` + 相关数据/服务/Web/E2E 测试：**全部通过（0 failed）**；
  - `mypy quantide`：**Success: no issues found in 545 source files**；
  - `python -m scripts.check_quality`：**4/4 PASS**；`git diff --check` 与 `python -m scripts.artifact_paths --check-layout`：**PASS**。

### 第二轮复评（`V06-ACCEPTANCE-BATCH1-FIX-REVIEW.md`）补充闭环

针对复评指出的 9 项剩余边界与升级残留，已全部核实并一次性收口：

| 项 | 第二轮补充修复要点 |
| --- | --- |
| **R1 日历** | `calendar.py::_validate_calendar_frame` 增加覆盖范围收缩校验（禁止截断历史前缀/尾部或减少交易日数）；`update()` 先 `save(df)` 落盘成功后再更新内存 `_data` 与帧，防止写盘失败造成内存/磁盘不一致；`load(..., fetch_missing=True)` 缺文件首载复用同一校验与先验后写逻辑。 |
| **R2 管理权限** | `system/datasource.py` 的 `save_config`、`enable_provider`、`sync_minute30_all` 与 `system/jobs.py` 的 `toggle_job`、`run_job` 均在副作用前统一调用 `require_admin(req)`，非管理员一律返回 `403` 且无写入/无调度。 |
| **R3 停牌证据** | `minute_gaps.py` 为 `.suspensions.json` 引入 `schema_version: 2` + `source: "explicit_suspension"` 封装，读端忽略无版本号的旧文件以自动重验历史缺口（不删已有分钟行情）；`tushare_minute.py::fetch_tushare_trading_status` 强制要求返回含 `ts_code`/`trade_date`/`suspend_type`/`suspend_timing` 四列，并严格过滤匹配目标 `ts_code`、`suspend_type == "S"`、全天停牌（`suspend_timing == ""`）且落在 `[start_date, end_date]` 内。 |
| **R4 分钟降级** | `multi.py::_try_minute_candidate` 将客户端构造/调用抛出的异常统一转为结构化错误进入同一决策路径（认证异常绝不尝试 BaoStock）；`_errors_allow_minute_fallback` 改为“无 `AUTH_ERROR` 且存在明确 `PERMISSION_DENIED`/`QUOTA_EXHAUSTED`（或每日试用限频）时降级 BaoStock 拉取完整窗口”，而字段错误 `INVALID_REQUEST` 不请求后备源；`fetch_trading_status` 原样透传 `BaostockThrottledError`。 |
| **R5 后台下载** | `wizard_sync.py` 新增原子同步所有权预留 `_claim_minute30_owner` / `_release_minute30_owner`，同事件循环连调两次 `start_minute30_background_sync` 返回 `(True, False)`，且仅所有者可清理 `minute30_running`；`data_sync.py::run` 遇到并发忙碌拒绝时将新任务标记为 `STATUS_FAILED`（不再残留 `pending`）。 |
| **R6/R7 同步范围** | `minute30_plan.py` 抽离统一解析器 `saved_minute_sync_fields()` 供 `maintenance.py` 复用；`data_market.py::_run_market_sync` 显式传 `include_minute=False`，确保手动补日线不会升级为全市场分钟下载；`minute_backfill.py::resolve_minute_assets` 对显式标的列表同样施加 `exchanges` 交集过滤。 |
| **R8 权限缓存** | `data_source_access.py` 的 `cached_tushare_minute_permission` 与 `load_access_report` 均校验 `isinstance(report, dict)`，合法非字典 JSON（如 `null`/`[]`）视为未知且不阻断日线路由；明确口径：首查即遇普通并发限频保持 `rate_limited`（缓存视为 `None` 未知，下次自动重试），而首查通过后在 20 次突发探测中触发限频/试用上限属已确认非正式分钟权限，写为 `denied` 并按 `CACHE_SECONDS`（900 秒）缓存（过期、换 Token 或强制重检自动失效）；补齐探测→写报告→路由端到端测试。 |
| **R9 字段契约** | `tushare_minute.py` 导出共享常量 `TUSHARE_MINUTE_REQUEST_COLUMNS`（请求字段）与 `TUSHARE_MINUTE_REQUIRED_COLUMNS`（必需字段），`data_source_access.py` 的 `AccessQuery` 支持 `required_columns`，令向导探测与实际抓取完全共用同一字段契约（缺可选 `vol`/`amount` 可通过，缺 OHLC 必需列判 `incompatible`/`INVALID_REQUEST` 且不降级 BaoStock）。 |

### 第三轮再评审（`V06-ACCEPTANCE-BATCH1-ROUND2-REVIEW.md`）修复闭环

针对再评审指出的全部 8 项问题（5 个 P1 + 3 个 P2），已逐项修复并完成端到端回归测试：

| 编号 | 修复要点 |
| --- | --- |
| **#1 & #4 停牌清单（R3）** | 在 `minute_gaps.py` 新增共享读端 `read_minute_suspension_manifest(path, raise_on_corrupt=...)`，严格校验 `schema_version == 2` 且 `source == "explicit_suspension"` 才认作有效（忽略无版本旧清单及非显式来源清单），并校验单条日期格式（回补端 `coverage_starts` 跳过坏日期等待重验不崩溃；`local_market_rules.py` 对坏日期/损坏文件显式抛出 `LocalMarketIncomplete`，同时保留 `bars/daily.suspensions.json` 原兼容读法）。 |
| **#2 只读列表与 Token 保密（R2）** | `system/jobs.py::index` 移除 `_init_scheduler_jobs()`，列表彻底只读，启动补跑仅由 `lifecycle.py` 承担；`system/datasource.py` 不再向 HTML `<input value>` 回传已保存的原文 Token，非管理员掩码/清空入口一律隐藏，管理员通过「保留留空 / 输入新值覆盖 / 勾选 `clear_tushare_token` 清空」安全操作。 |
| **#3 跨入口后台所有权（R5）** | `wizard_sync.py` 新增 `reset_core_sync_status()` 并在 `init_wizard.py` / `_run_data_sync` 统一调用，核心初始化不再抹除外部设置页持有的 `minute30_running` 状态；同时在 `start_minute30_background_sync` 的 `done_callback` 与 `stop_wizard_sync()` 对称释放 `_minute30_owner_id`，杜绝同一事件循环轮次提前取消造成所有权残留。 |
| **#5 日历历史与未来拆分校验（R1）** | `calendar.py::_validate_calendar_frame` 分开校验 `<= today` 的已发生历史交易日与未来排程：允许从 Tushare（含未来交易日）换回 BaoStock（只到 `today`），同时阻止任何历史前缀或历史中间日期丢失（即使同时新增未来交易日也不允许抵消）。 |
| **#6 认证失败整批中止（R4）** | `minute_backfill.py::_raise_if_auth_error` 与 `_commit_asset` 在捕获 `AUTH_ERROR` 时立即抛出 `SourceSyncError(kind=AUTH_ERROR)` 中止整批回补并保留原错误，不再继续用无效 Token 跑完其余全部标的。 |
| **#7 探测与下载同契约（R9）** | `tushare_minute.py::_normalize_tushare_minute_frame` 与 `data_source_access.py::_read_check` 共用 `TUSHARE_MINUTE_REQUIRED_COLUMNS`（强制要求 `ts_code` + `trade_time` + OHLC）及证券身份一致校验（拒绝用请求 `asset` 伪造 `ts_code` 或用 `date` 替代 `trade_time`，返回不匹配代码判失败/不兼容）。 |
| **#8 词表/汇总/三态与 Token 绑定（R4/R8）** | `budget.py` 抽离共享精确词表 `DAILY_TRIAL_KEYWORDS`（移除宽泛的 `"daily"` 防止误伤 `"daily maintenance timeout"`）；`data_source_access.py::_summarize_minute_burst` 按 `invalid_token > denied/rate_limited > incompatible > unavailable` 优先级汇总并发探测；未知 `stk_mins` 状态统一返回 `minute_source = "tushare_unconfirmed"`；`multi.py` 将运行期分钟拒绝状态 `_tushare_minute_denied_token_fp` 绑定至当前 Token 指纹，换新 Token 后同一长任务/会话立即恢复优先试探 Tushare。 |

### 第四轮复评（`V06-ACCEPTANCE-BATCH1-ROUND3-REVIEW.md`）修复闭环

针对第四轮提出的全部 8 项调用链与边界问题（5 个 P1 + 3 个 P2），已逐项修复并补齐独立回归测试：

| 编号 | 级别 | 修复要点 |
| --- | --- | --- |
| **1. 向导首装调度（#2）** | P1 | `lifecycle.py::start_runtime_services` 增加幂等守卫 `runtime_services_started`（在 `shutdown_components` 复位）；`wizard_runtime.py::bootstrap_runtime_for_initialized_app` 在有效 runtime 首次挂载后调用 `start_runtime_services(root_app)` 注册每日维护与追踪服务，同时保持 `GET /system/jobs/` 只读。 |
| **2. 禁用作业重启用（#2）** | P1 | `system/jobs.py` 抽离 `_ensure_scheduler_started()` 与 `_register_predefined_job()`；`_toggle_job(job_id, True)` 在启动时被跳过的作业 `get_job()` 为空时直接补注册 APScheduler Cron 作业（而非仅恢复已注册项），且 `toggle_job` 路由在冷内存状态下先读取持久化开关。 |
| **3. 分钟后台所有者公告顺序（#3）** | P2 | `wizard_sync.py` 抽离 `_claim_minute30_for_request()`，在 `_run_data_sync` 与 `_run_minute30_sync` 中先原子占槽再发布 `minute30_*` 对外状态，避免覆盖设置页持有的外部 `all_shsz` 状态；同步为并发驱动协程与进度回调加上所有者校验。 |
| **4. 停牌清单严格格式校验（#1/#4）** | P2 | `minute_gaps.py` 移除日期 `[:10]` 截断，严格要求 `str` 型 `YYYY-MM-DD`、整型 `schema_version == 2` 及列表型标的日期值；宽松模式丢弃坏条目，严格快照读端一律抛出 `LocalMarketIncomplete`。 |
| **5. 日历修改起始日保历史（#5）** | P1 | `calendar_frames.py` 新增 `calendar_earliest_date()` 与 `merge_preserved_calendar_prefix()`，`calendar.py::Calendar.update` 按 `min(configured_start, earliest)` 请求并在上游截断起止时保留早于起始日的已有历史段，同时继续拒绝起始日后的任何历史缺口。 |
| **6. 认证分类与停牌状态中止（#6/#8）** | P1 | `budget.py::classify_source_error` 与 `data_source_access.py::_failure_status` 统一将 `AUTH_ERROR`（含 `401 Unauthorized`/Token 无效）优先级置于每日试用上限和普通限流之前；`tushare_minute.py::fetch_tushare_trading_status` 与 `multi.py::fetch_trading_status` 遇到鉴权错误立即抛出 `SourceSyncError(kind=AUTH_ERROR)` 中止批次，不再转为空表或降级 BaoStock。 |
| **7. 越界分钟行裁剪与样本共规范（#7）** | P1 | `tushare_minute.py::normalize_tushare_minute_frame` 在下载分块时按 `[chunk_start, chunk_end]` 裁剪越界交易日；`minute_coverage.py::_require_session_minutes` 显式拒绝包含请求区间外交易日的行情；`data_source_access.py::_read_check` 复用同一 `normalize_tushare_minute_frame` 校验 `stk_mins` 样本（`trade_time=null` 或非数值价格判 `incompatible`）。 |
| **8. 在途换 Token 与 `close()` 复位（#8）** | P2 | `multi.py::fetch_minute_bars` 在发起 Tushare 分钟请求前捕获 `request_token_fp` 并传入 `_tushare_minute_decision`，使拒绝只绑定给发起请求时的凭据；`MultiSourceDataFetcher.close()` 改为复位 `_tushare_minute_denied_token_fp = None`。 |
