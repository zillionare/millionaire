# 夜间自主实现进度（2026-11-24）

执行约定见 [OVERNIGHT-PLAN.md](OVERNIGHT-PLAN.md)，自行拍板的决定见 [DECISIONS.md](DECISIONS.md)。
时间均为 Asia/Tokyo（JST）。标题时间是该步骤提交的 `git log` 时间；此前若干条记录的时间晚于实际提交时间，已按 `git log` 校正。

## 2026-11-24 01:05 启动与 M1 准备
- 状态：进行中
- 提交：无
- 检查：`git status` 干净（仅 `.louke/project/reviews/2026-11-24/` 未跟踪）；`15fea20` 为基线；`.venv/bin/python` 3.13.14 可用；`python -m scripts.artifact_paths` → `/private/tmp/millionaire/86bf9d000c05`；`tests/unit/quantide/test_cli.py` 2 passed（冒烟）。
- 下一步：从 `15fea20` 拉 `codex/v05-002-data-sources`，写 002 四份文档。
- 阻塞/待维护者：无。

## 2026-11-24 01:20 M1/M2 文档 + WP-1 数据契约
- 状态：进行中
- 提交：待提交
- 检查：`ruff check`/`ruff format`/`flake8`（CCR001）/`mypy quantide/data/datasets` 全过；`tests/ground_truth/datasets` 25 passed。
- 已完成：002 四份文档（spec/interfaces/acceptance/test-plan）经两轮 neon 评审并按 story 修订；`quantide/data/datasets/{schema,errors,ports,validation,compare,samples,registry,wind_tunnel}.py` 骨架；手算 oracle 测试。
- 下一步：第三轮评审结果回来后再定稿；接着做样本集生成（Tushare+BaoStock，联网仅此一步）与 CLI。
- 阻塞/待维护者：无。第三轮 neon 评审仍在运行（>6 分钟未返回）。

## 2026-11-24 01:32 样本集完成
- 状态：完成
- 提交：`c7f279e` 002 文档 + 数据契约底座；`f532e57` 验收样本集
- 检查：`check_quality` 四项全 PASS；`mypy quantide` 433 文件无错；样本集 8 个文件共 148 KB（最大 73 KB），全部通过 L1 校验；`git diff --check` 干净；pre-commit 全过。
- 已完成：第三轮 neon 评审意见已逐条处理（dt 列统一、指纹加 `sample_digest`、停牌行规则、退出码统一、BJ 历史层不惩罚、L3 抽样确定化、aux 合并四条规则、sync 门禁、补 AC-5225～5228 与三节接口契约）。样本集含 13 个近期 case 与 9 个历史 case。
- 下一步：为 schema/ports/validation/compare/samples/registry/wind_tunnel 写 L2 单测；再做 CLI 与服务层。
- 阻塞/待维护者：无。

## 2026-11-24 02:05 Provider 发现、服务层与 CLI
- 状态：完成
- 提交：待提交
- 检查：`check_quality` 四项 PASS；`mypy quantide` 436 文件无错；`--check-layout` 通过；`tests/unit/quantide/data/datasets` + `tests/ground_truth/datasets` 113 passed。
- 已完成：`discovery.py`（容错发现 + 6 类跳过原因）、`provider_service.py`（check/register/enable/list 共享服务层）、`provider_cli.py`（init/check/register/enable/list + sample install）、CLI 接线；修掉一个真实缺陷（expected 侧未按请求市场收窄，导致按市场分次校验时误报“样本键未被返回”）。
- 下一步：内置 Tushare/BaoStock Provider 适配器 + 离线夹具；存储写入（日线合并列 + aux 分区）；消费侧完整性门禁。
- 阻塞/待维护者：无。

## 2026-11-24 02:35 标准存储写入与 sync
- 状态：完成
- 提交：待提交
- 检查：`check_quality` 四项 PASS；`mypy quantide` 438 文件无错；数据集相关测试 162 passed；`provider sync` 端到端实测（写入 aux 分区、幂等、拒绝未启用键）通过。
- 已完成：`data/datasets/store.py`（aux 分区写入/读取、幂等 upsert、按状态合并的四条规则、aux_shadowed）、`service/provider_sync.py`（注册+PASS 门禁、按启用键限权、`not_enabled` 拒绝、幂等）、`millionaire provider sync`。
- 下一步：内置 Tushare/BaoStock Provider 适配器与离线夹具；消费侧完整性门禁 `REQUIRED_DATASETS`；Web 数据源页；Skill 与文档。
- 阻塞/待维护者：无。

## 2026-11-24 03:10 内置 Provider 适配器与离线夹具
- 状态：完成
- 提交：待提交
- 检查：`tests/unit` + `tests/ground_truth` 全量 **5855 passed, 3 skipped**（312 秒，无回归）；`check_quality` 四项 PASS；`mypy quantide` 440 文件无错。
- 已完成：`builtin.py`（Tushare 六项核心 + BaoStock 30m 的纯映射函数，单位/时区/缺失语义按契约）、`builtin_fetch.py`（九类错误分类，token 缺失 → `invalid_credential`）、`tests/assets/datasets/` 录制夹具 7 份、`test_builtin.py` 19 项离线回放。
- 修掉的真缺陷：BaoStock 映射丢 `asset` 列；`with_columns` 内条件 `pl.lit(None).alias()` 丢别名导致 `security_list` 缺列；BaoStock `time` 用 `%f` 触发 chrono 警告，改为前 14 位解析。
- 下一步：消费侧完整性门禁（`REQUIRED_DATASETS` / 市场路由）、Web 数据源页、Skill 与文档。
- 阻塞/待维护者：无。

## 2026-11-24 03:40 消费侧门禁、变异用例、Skill 与文档
- 状态：完成
- 提交：待提交
- 检查：`check_quality` 四项 PASS（mutations.py 曾因新增用例超 1000 行，已把数据集用例抽到 `quantide/audit/dataset_mutations.py`）；`mypy quantide` 443 文件无错；数据/质量/金标准 239 passed；`mkdocs build --strict` 通过；`--check-layout` 通过；6 个 MUT-52xx 全部 killed。
- 已完成：`example_pool.py`（固定 30 只标的 + 三档模式）、`readiness.py`（REQUIRED_DATASETS、市场路由、完整性、本地覆盖）、MUT-5201/5202/5204/5205/5207/5208、`skills/millionaire-provider-authoring/SKILL.md`（含 `.github` 副本）、`docs/data-providers.md`、`docs/data-wind-tunnel.md`、`docs/ai-development.md` 增补、`mkdocs.yml` 导航。
- 下一步：Web 数据源页（`artifact_kind` 与向导三档）；之后转 003 文档。
- 阻塞/待维护者：无。

## 2026-11-24 04:05 Web 数据源页
- 状态：完成
- 提交：待提交
- 检查：`tests/unit/quantide/web` 2689 passed, 2 skipped；`check_quality` 四项 PASS；`mypy quantide` 444 文件无错。
- 已完成：`quantide/web/pages/provider_panel.py`（按（数据集,市场,周期）列出现有 Provider 与五态徽章、当前启用者、跳过诊断；不渲染 token、不提供源码编辑）、`/system/datasource` 页面接入与 `/provider/enable` 路由（与 CLI 共用 `provider_service.enable`）、15 项面板单测。
- 修掉的真缺陷：`DATASET_ORDER` 手写清单与 `CORE_DATASETS` 重复触发 R0801，改为从 schema 派生。
- 说明：一次 `tests/unit/quantide/web` 全量跑出现 474 errors，排查是我漏了 `--allow-hosts` 回环参数，不是回归；按仓库标准参数重跑 2689 passed。
- 下一步：初始化向导 30 分钟线三档；`artifact_kind` 会话字段；随后转 003 文档。
- 阻塞/待维护者：无。

## 2026-11-24 04:40 初始化向导 30 分钟线三档
- 状态：完成
- 提交：待提交
- 检查：`tests/unit/quantide/web` 2698 passed, 2 skipped；`check_quality` 四项 PASS；`mypy quantide` 444 文件无错。
- 已完成：`Step5_DataSetup` 增加“30 分钟线”三档（`example_pool` 默认 / `all_shsz` / `none`，含北交所提示与补齐入口说明）；`AppState.minute30_mode` 持久化并做取值校验；`save_data_init_config(minute30_mode=...)` 拒绝非法值；向导提交与下载路径都带上该字段；9 项新测试。
- 说明：`init_wizard.py` 因新增接线达到 1006 行（>1000），把字段规整函数移到 `wizard_state.py::_normalize_minute30_mode`，并把一处三行构造压成两行，回到 999 行；未放宽阈值。
- 下一步：`artifact_kind = data_provider` 会话字段；然后开 003 分支写文档。
- 阻塞/待维护者：无。

## 2026-11-24 04:55 工作台 artifact_kind
- 状态：完成
- 提交：待提交
- 检查：`tests/unit/quantide/service` 1381 passed；`tests/unit/quantide/web` 2698 passed；`check_quality` 四项 PASS；`mypy quantide` 444 文件无错。
- 已完成：`ai_studio_store` 会话增加 `artifact_kind`（`factor`/`data_provider`），创建时校验，创建后不可改；5 项测试。
- 002 实现里程碑 M3 的主体已完成（数据集契约、样本集、风洞、CLI、注册/同步、内置适配器、消费侧门禁、Web 页、向导三档、Skill、文档、工作台类型）。未做：数据源工坊的四工具运行时循环（复用因子工坊内核的接线），留给后续；已在 PROGRESS 记为待办。
- 下一步：开 `codex/v05-003-multi-interval`，写 003 四份文档并评审。
- 阻塞/待维护者：无。

## 2026-11-24 03:02 003 文档 + 策略重命名（M4 + M5 第一步）
- 状态：完成
- 提交：待提交
- 检查：`tests/unit` + `tests/ground_truth` + `tests/quality` **5942 passed, 3 skipped**；`check_quality` 四项 PASS；`mypy quantide` 444 文件无错。
- 已完成：
  - 003 四份文档（spec/interfaces/acceptance/test-plan），经 neon 评审后修订：补 30m 默认池与耗时预算、拆分 30m 收益标签与 1M 截面秩标签、补盘中槽位卖出口径、补 5 个 30m 因子契约、补报告聚合规则与徽章入参、补退出码语义、补实战/Shadow-Run/重启幂等/跨周期消融/PIT 与费用验收、修正 FR/AC 编号与变异-AC 映射。
  - 策略重命名：`MLMomentumReversalStrategy` → `LightGBM1DStrategy`、`LightGBM30mSmokeStrategy` → `LightGBM30mStrategy`，含 3 个源文件、5 个测试文件、2 个设计文档与 35 处引用；`scripts/replay_decision.py` 同步。
- 修掉的真缺陷：`scripts/` 与 `tests/unit/test_runtime_script_paths.py` 的旧模块别名导致收集期 ImportError（我的首轮扫描漏了 `scripts/`）；选股弹窗标题直接显示类名而非 `DISPLAY_NAME`（改名后才暴露）。
- 未做：`LightGBM1MStrategy` 新增、30m 真实 ML 决策/标签实现、策略风洞 S1–S5 服务、`millionaire strategy` CLI、策略 Skill 与文档。这些是 003 实现（M5）的剩余主体，按计划顺序留给后续。
- 阻塞/待维护者：无。

## 2026-11-24 03:26 LightGBM1MStrategy（M5 第二步）
- 状态：完成（策略骨架与标签/特征/排序）
- 提交：待提交
- 检查：`tests/unit` + `tests/ground_truth` + `tests/quality` **5964 passed, 3 skipped**；`check_quality` 四项 PASS；`mypy quantide` 446 文件无错。
- 已完成：`lightgbm_1m.py`（`BAR_INTERVAL="1M"`、`STRATEGY_ID="lightgbm_1m"`、`REQUIRED_DATASETS` 五项、月末决策 + 下月首日开盘执行、top-k 调仓、复用月度意图存储与 `next_open`）；`_ml_monthly.py`（月末特征、下月截面秩标签含 purge、确定性排序模型、共享 `monthly_identity`/`submit_monthly_intent`/`monthly_intent_payload`）；`MonthlyMAStrategy` 与新策略共用月度管道以消除重复；12 项手算 oracle + 10 项策略测试。
- 说明：当前排序模型是可离线验证的确定性线性混合器，LightGBM 训练面板接入留待后续；标签、purge、执行与指纹契约已按 spec 落地并有手算对拍。
- 未做：`LightGBM30mStrategy` 的真实 ML 决策/标签（现仍是均线择时骨架）、策略风洞 S1–S5 服务、`millionaire strategy` CLI、策略 Skill 与两份新文档。
- 阻塞/待维护者：无。

## 2026-11-24 03:33 30 分钟 T+1 标签与成交时点可卖判定
- 状态：完成（标签/可卖模块 + 手算 oracle）
- 提交：待提交
- 检查：`check_quality` 四项 PASS；`mypy quantide` 447 文件无错；`tests/ground_truth/datasets` + `tests/unit/quantide/strategies` 193 passed；`--check-layout` 通过。
- 已完成：`_ml_intraday_labels.py`——`ReturnLabelSpec`（`next_bar_open` 入场、次日首根 bar 开盘退出）、`compute_minute_labels`（退出日无 bar → `null`，不顺延）、`purge_mask`（只保留退出时点已成熟的样本）、`available_to_sell`/`sell_is_legal`（按**成交时点**判定 T+1 可卖）；12 项手算 oracle，含“日内往返不是标签”的反例断言。
- 说明：`purge_mask` 用 UTC 归一后再比较，避免 aware/naive 混用；这轮踩了 polars 时区比较的三个坑，已记入经验。
- 未做：把该标签接入 `LightGBM30mStrategy` 的真实 ML 决策（当前 30m 策略仍是均线择时骨架）、策略风洞 S1–S5 服务、`millionaire strategy` CLI、`rule_30m`/`rule_rotation` 模板、策略 Skill 与两份新文档。
- 阻塞/待维护者：无。

## 2026-11-24 03:46 策略风洞 S1–S5 与仿真门禁
- 状态：完成（检查框架与门禁；S2–S5 的执行器由调用方注入）
- 提交：待提交
- 检查：`tests/unit` + `tests/ground_truth` + `tests/quality` **6004 passed, 3 skipped**；`check_quality` 四项 PASS；`mypy quantide` 448 文件无错；MUT-5301/5302/5306/5307 全部 killed。
- 已完成：`service/strategy_wind_tunnel.py`——S1 契约与静态禁网/禁系统时间/禁 forming bar 扫描、S2 零成交判 `INCONCLUSIVE`、S3 截断扰动首个差异、S4 成交时点超卖 `FAIL` 与账户守恒、S5 两次运行一致性；`compose_status` 聚合；`strategy_fingerprint` 纳入因子/标签/对齐/预设/区间；`badge_for` 的 `STALE` 判定；`require_paper_eligible` 仿真硬门禁；28 项测试；4 个变异用例。
- 说明：`STRATEGY_ID` 保持仓库既有的类名约定（`LightGBM1DStrategy` 等），S1 同时接受类名与 snake_case；这与 DECISIONS D-19 初稿相反，已记为新决定。
- 未做：把 S2–S5 接到真实回测引擎（当前注入式，离线可测）、`millionaire strategy` CLI、`rule_30m`/`rule_rotation` 模板、策略 Skill 与两份新文档、30m 策略的真实 ML 决策替换均线择时。
- 阻塞/待维护者：无。

## 2026-11-24 03:58 策略 CLI 与规则模板
- 状态：完成
- 提交：待提交
- 检查：`check_quality` 四项 PASS；`mypy quantide` 455 文件无错；service/strategies/ground_truth/quality 1673 passed。
- 已完成：`millionaire strategy init/check/list`（JSON 信封、`0/2/3/4` 退出码、`paper_eligible`）；`quantide/strategies/templates/`（`rule_30m` 由原 30 分钟均线择时改写、`rule_rotation` 新增、`scaffold` 生成自包含文件、`_pending` 共享挂单检查）；`service/cli_exit.py` 统一退出码；17 项 CLI/模板测试（含“生成的模板原样通过 S1”）。
- 修掉的真缺陷：脚手架生成的类名直接用了 snake_case（`class my_breakout`），S1 会拒绝；改为 PascalCase 派生。
- 未做：`docs/multi-interval-strategies.md`、`docs/strategy-wind-tunnel.md`、`skills/millionaire-strategy-authoring/SKILL.md`、`millionaire-factor-mining` 的策略名同步、`docs/strategies.md` 等既有文档更新、把 S2–S5 接入真实回测引擎、30m 策略的真实 ML 决策。
- 阻塞/待维护者：无。

## 2026-11-24 04:01 策略 Skill 与文档
- 状态：完成
- 提交：待提交
- 检查：`check_quality` 四项 PASS；`mypy quantide` 455 文件无错；`mkdocs build --strict` 通过；`--check-layout` 通过；`git diff --check` 干净。
- 已完成：`skills/millionaire-strategy-authoring/SKILL.md`（含 A 股陷阱清单，`.github` 副本）、`docs/multi-interval-strategies.md`、`docs/strategy-wind-tunnel.md`、`docs/ai-development.md` 增补、`mkdocs.yml` 导航。`millionaire-factor-mining` Skill 的策略名在改名提交中已同步。
- 003 文档里程碑（M4）与 M5 的主要可交付部分已完成；剩余为需要真实回测引擎接线的 S2–S5 执行器、30m ML 训练面板、Shadow-Run 30m ML 路径。这些属于“接引擎”的集成工作，已在两份文档与 PROGRESS 中标为规划中。
- 剩余夜间时间用于：全量回归、把未接线的项在文档中如实标注、准备交接摘要。
- 阻塞/待维护者：无。

## 2026-11-24 04:36 全量回归与 e2e 核查
- 状态：完成
- 检查：`tests/unit` + `tests/ground_truth` + `tests/quality` **6021 passed, 3 skipped**；`tests/e2e` 全量 277 passed / 6 failed / 22 skipped。
- e2e 失败逐条核查（用 `15fea20` 建临时 worktree 对照）：
  - `test_ce_parity.py::test_backtest_runner_monthly_signal_does_not_fill_before_next_open`：**基线同样失败**，属既有问题。
  - `strategy_example/test_dual_ma.py` 2 项：**基线同样失败**，既有问题。
  - `web/test_ai_studio_closed_loop.py` 2 项：全量跑时失败，**单独运行均通过**（分别 210 秒 / 4.8 秒），判定为全量并发资源竞争，不是本次回归。
- 结论：本次两个分支未引入 e2e 回归；4 个既有失败已记录，未在夜间擅自修改（不在 002/003 范围，且改动会牵动回测引擎）。
- 待维护者：既有 e2e 失败是否需要单独立项。

## 2026-11-24 09:24 夜间续作 1/4：策略风洞 S2–S5 接真实回测引擎
- 状态：完成
- 提交：`06556cc` feat(strategies): run the S2–S5 wind tunnel on the real backtest engine
- 检查：`check_quality` 四项 PASS；`mypy quantide` 459 文件无错；新增 `test_strategy_engine.py` 17 项与 `test_strategy_engine_tunnel.py` 6 项全过；`tests/unit/quantide/service` + `tests/unit/quantide/strategies` + `tests/unit/quantide/audit` **1684 passed**（276.95 秒，无回归）；`--check-layout` 通过；`git diff --check` 干净。
- 已完成：
  - `service/strategy_market.py`：把随仓库提交的样本集装配成自洽的离线市场——补齐日历网格、按标的向前填充限价/复权因子、只保留窗口内每个交易日都有 bar 的标的（避免样本空洞被误判成策略错误），并按 30m/1d/1M 各自解析默认窗口（1M 从最新连续块起点起算，留出训练历史）。
  - `service/strategy_engine.py`：在隔离子进程（时间/内存预算）里驱动真实 `BacktestRunner`/`BacktestBroker`；S2 冒烟、S3 截断扰动（截断点前的订单/成交/信号逐位一致，成交按**下单时点**归入前缀，因此截断日下午发单、次日开盘成交仍属前缀）、S4 账户（在 Broker 的成交时点可卖校验上埋点，靠 Broker 拒单兜底即 `oversell_at_fill` 判 FAIL）、S5 两次运行摘要一致。
  - `strategy_wind_tunnel.real_engine_inputs` 与 `sample_data_hash`：指纹纳入样本集内容哈希，改样本即 `STALE`；`millionaire strategy check` 改为真实执行，环境不可用时如实报 `INCONCLUSIVE`，不再用注入空跑。
- 下一步：30m 策略真实 ML 决策。
- 阻塞/待维护者：无。

## 2026-11-24 09:29 夜间续作 2/4：LightGBM30mStrategy 真实 ML 决策
- 状态：完成
- 提交：`114555c` feat(strategies): give LightGBM30mStrategy a real cross-sectional ML decision
- 检查：`check_quality` 四项 PASS；`mypy quantide` 459 文件无错；`test_lightgbm_30m.py` 14 项、`test_minute_factors.py` 9 项全过；`tests/unit/quantide/strategies` + `tests/unit/quantide/factors` + 策略 CLI 共 **246 passed**。
- 已完成：
  - `factors/minute_factors.py`：接口契约 §10 的五个 30m 因子（日内开盘以来收益、VWAP 偏离、量比、日内已实现波动、距涨停距离），按 `asset` 分组、逐 bar 只用已闭合历史、输入缺失给 `null`。
  - `_ml_intraday.py`：训练与推理共用一份面板——30m 因子 + **前一交易日**日线因子（d 日收盘值从 d+1 起才出现）、T+1 收益标签、先 purge 再切窗口、单线程固定种子 LightGBM（D-22）。
  - `lightgbm_30m.py`：默认池 `EXAMPLE_POOL_30M`（20–50 只，越界拒绝不截断）、每槽位截面 top-k、卖出只卖成交时点可卖数量、每槽位发布决策供 Shadow 使用；原均线择时只保留为 `rule_30m` 模板。
- 说明：`scripts.check_quality` 与 pre-commit 的 `ruff format` 在首轮提交时改写文件导致提交中止，重新格式化并复跑测试后提交；无 `--no-verify`。
- 下一步：月线真实 LightGBM 训练。
- 阻塞/待维护者：无。

## 2026-11-24 09:49 夜间续作 3/4：LightGBM1MStrategy 真实 LightGBM 训练
- 状态：完成
- 提交：`efdcf45` feat(strategies): train LightGBM1MStrategy on the monthly rank panel
- 检查：`check_quality` 四项 PASS；`mypy quantide` 459 文件无错；`test_monthly_rank.py` 16 项、`test_lightgbm_1m.py` 10 项全过；三个内置 ML 策略的“真实风洞全 PASS”测试各 1 项全过（90 秒）。
- 已完成：`monthly_feature_panel` 按信号月因果重建月末特征；`MonthlyRankModel.fit(..., features=...)` 用 `cs_rank` 标签训练单线程确定性 LightGBM，样本不足或没有面板时退回确定性 rank-mean 并在 `feature_mapping()` 如实标注引擎；1M 策略接入面板重训，未配置池时默认 `EXAMPLE_POOL_30M`。
- 修掉的真缺陷（S5 确定性）：月度意图账本是进程级持久文件，`offline_market` 只在 `monthly_intents` 模块里替换，而两个月度策略在 import 时按名绑定了 `monthly_intent_store`，隧道因此读到了上一次运行遗留的意图，两次相同运行结果不同；改为同时替换所有持有该引用的模块，并为每次运行分配 `scratch` 下的私有账本。
- 说明：1M 默认窗口改为从最新连续块起点起算（而非只取最近 N 个月），否则第一个决策月没有足够标签训练，模型为空导致首月不决策、两次运行结果分叉。
- 下一步：30m Shadow-Run ML 路径。
- 阻塞/待维护者：无。

## 2026-11-24 09:59 夜间续作 4/4：30m ML Shadow-Run 路径
- 状态：完成
- 提交：`4a7f23e` test(strategies): pin the 30m ML Shadow-Run evidence and restart idempotence
- 检查：`check_quality` 四项 PASS；`mypy quantide` 459 文件无错；`test_shadow_30m_ml.py` 3 项 + 风洞集成 9 项共 12 passed（112 秒）；`--check-layout` 通过；`git diff --check` 干净。
- 已完成：确认 `IntradayShadowRunner` 逐已闭合槽位回放的就是回测同一份策略代码（无 Shadow 专用分支），30m 策略每槽位发布 `engine=LightGBM` 的决策并被落盘为 `shadow` 信号；新增测试固定三件事——ML 路径在 Shadow 账户里真实成交、每交易日 8 个槽位各一条决策、进程重启后从最近已闭合槽位继续且历史不被改写（与一次不中断运行逐槽位一致）。
- 下一步：全量回归与 e2e。
- 阻塞/待维护者：无。

## 2026-11-24 10:35 全量回归、e2e 与收尾文档
- 状态：完成
- 提交：`54d438a` fix(strategies): restore shared singletons and free queued sell slots（代码/测试/文档）；本文件的进度更新随后单独提交
- 检查：`tests/unit` + `tests/ground_truth` + `tests/quality` **6068 passed, 3 skipped**（612 秒，标准离线参数）；`check_quality` 四项 PASS；`mypy quantide` 459 文件无错；`mkdocs build --strict` 通过；`--check-layout` 通过；`git diff --check` 干净。
- 本轮回归中发现并修掉的自身缺陷（不是放宽门禁）：
  - `test_shadow_30m_ml.py` 直接给进程级 `StrategyRuntimeManager._latest_completed_30m_bar` 赋值，污染了后续 `test_strategy_tracking.py`；改为 `monkeypatch.setattr`，并给 `offline_market` 加回归测试固定“退出时恢复 calendar/stock_list/daily_basic/minute_bars/月度账本”。
  - 两个依赖旧类文案的测试（`test_builtin_strategy_descriptions.py`、`test_benchmarks.py::…chinese_display_name`）同步到新策略（`2.0.0` / “30 分钟机器学习选股”）；`test_runner_30m_minute_coverage.py` 不再借用已被替换的 `_sellable_shares`。
  - 30m 策略卖出后立即释放槽位，同一槽位可补齐买入（之前会空等一根 bar）。
- e2e（与本次改动相关的分组）：`strategy_discovery` + `strategy_v2` + `strategy_example` + `test_v05_30m_ledger.py` **62 passed / 2 failed**，失败是既有 `strategy_example/test_dual_ma.py` 两项（滑点 0.001 使成交价 8.008/6.993）；已在 `7b6be11` 的临时 worktree 上复现同样两项失败，确认既有。
- 文档：`docs/design/lightgbm_30m.md` 由“均线冒烟示例合同”改写为真实 30 分钟 ML 合同（决策/特征/T+1 标签/purge/执行/Shadow）；`docs/multi-interval-strategies.md` 的实现状态表改为已实现；`mkdocs.yml` 导航标题同步；`rule_30m.py` 的历史说明不再出现旧类名（`quantide/` 与 `skills/` 旧名零命中，AC-5302）。
- e2e 里的 `tests/e2e/web/test_ai_studio_closed_loop.py` 两项（`test_web_studio_real_tools_repair_against_local_market`、`test_web_studio_cancel_stops_real_wind_tunnel`）在独立运行时也失败（报“timed out waiting for AI studio background round”）。已在 `7b6be11` 的临时 worktree 上复跑：**同样两项失败、其余 3 项通过**，确认属既有问题，且这两项只走**因子**风洞、不引用任何策略代码，与本轮改动无关，未在夜间修改。
- 待维护者：上述既有 e2e 失败（`strategy_example/test_dual_ma.py` ×2、`test_ai_studio_closed_loop.py` ×2）是否需要单独立项。

## 2026-11-24 12:05 夜间续作修正：去掉 type: ignore，补 AC-5326/AC-5327/AC-5322，样本日历可加载
- 状态：完成
- 提交：`01980dd` refactor(strategies): observe the engine through seams, not class patching；`954cb68` refactor(strategies): drop type suppressions and add parity/shadow evidence；`bcfeebb` docs(strategies): document the parity, shadow and latency evidence
- 背景：协调者复核指出上一轮报告写“无新增 `noqa`/`type: ignore`/`pragma`”，但 `7b6be11..HEAD` 实际新增了 5 处（`strategy_engine.py` 4 处、`test_shadow_30m_ml.py` 1 处）。这是报告与事实不符，本轮全部移除，并补齐上一轮列出的缺口。
- 去掉抑制的方式（不是 `cast`/`Any` 掩盖）：
  - `BacktestRunner(broker_class=...)`：默认 `None`，每次运行解析为模块当前的 `BacktestBroker`（既有测试的模块级替换仍生效）；风洞传入记录用的 `RecordingBacktestBroker` 子类，覆写 `_validate_sell_shares`/`_execute_trade` 只记录、不改撮合语义，替换掉原先对 `AbstractBroker` 的运行时打补丁（也消除了跨测试泄漏风险）。
  - `_import_strategy` 用 `isinstance/issubclass(..., BaseStrategy)` 校验后返回 `type[BaseStrategy]`。
  - 观测类用 `type(name, (strategy_class,), namespace)` 构造，签名是 `type[BaseStrategy]`。
  - Shadow 测试构造真实的 `StrategyRuntime` 数据类。
- 缺口 1（AC-5326）：新增 `shadow_report`，在离线样本上跑真实 paper 路径（`ShadowBroker` + 持久 next-open 意图账本 + 策略本体），统计会话数、发布的决策数与成交数。三个内置 ML 策略均 `ran=True`（1d 120 会话/120 决策/10 成交；30m 7 会话/56 决策/6 成交；1m 21 个月末决策/4 成交）。为让 1m 也有可审计的决策，`LightGBM1MStrategy` 现在像日线策略一样发布 `_decision`。
- 缺口 2（AC-5327）：新增 `quantide/service/strategy_parity.py`，同一区间、同一费用下把真实回测与真实 paper 回放逐笔对比（标的/方向/数量/价格/费用）；三个策略全部 `identical=True`。为此修正了两处真实口径分歧：`ShadowBroker.buy_amount` 现在与回测同口径（最坏成交价 + 费用折算、买入整手），清仓允许零股卖出。
- 缺口 3（AC-5322）：`test_strategy_timing_budget.py` 固定实测——默认池、48 个已预热槽位 p50 48.3 ms、**p95 51.6 ms**、max 54.0 ms，整日 8 槽位约 381 ms；预算 5 s / 40 s，未超预算，已写入 spec FR-5302 与本文档。
- 缺口 4：`Calendar._build_frames_arrow` 同时接受布尔与 0/1 的 `is_open`（provider 端口契约是布尔，Tushare/BaoStock 历史文件是整数），样本 `calendar.parquet` 现在可直接 `Calendar.load`；确认 002 契约本就规定布尔，因此改的是加载器而不是样本 schema。
- 顺带修掉的真缺陷：`purge_mask` 把带时区的决策时刻折算成 UTC 再与交易所本地无时区的 bar 比较，带时区的 10:00 被当成 02:00，会放行尚未闭合的标签（D-30）；新增回归测试。
- 说明：`ruff format` 在两次提交的 pre-commit 阶段改写了文件并中止提交，格式化后复跑测试再提交；全程未用 `--no-verify`。

## 2026-11-24 12:40 全量回归发现的串扰与修复
- 状态：完成
- 提交：`bb22ec2` fix(strategies): scope the tunnel's global patches so nothing leaks（前序：`954cb68`、`bcfeebb`、`3d226b6`、`d05396d`、`18d1b30`）
- 检查：`check_quality` 四项 PASS；`mypy quantide` 460 文件无错；单测受影响组合全过（见下）。
- 修掉的三处自身缺陷（都是本轮新代码引入，全量套件才暴露）：
  - **全局 preflight 被永久关闭**：风洞与一致性回放把 `data_coverage.validate_minute_backtest_coverage` 直接替换成 lambda 且不恢复，导致同进程后续调用（含 `tests/unit/quantide/web/test_strategy.py` 的 30m 预检用例）拿不到应有报错。改为有作用域的 `coverage_bypassed()` 上下文，退出即恢复。
  - **单向行情状态残留**：`offline_market` 只恢复 calendar/股票列表/bar store，没恢复 `DailyBars` 自己的日期索引、包级分钟 store（preflight 读它）与面板缓存身份；后续读者会把样本日历当成仍在使用。三者都改为快照+恢复。
  - **面板缓存键退化**：日线库未连接时 `_bars_fingerprint` 退化成常量，同进程里两个不同行情库可能共用同一条缓存面板；该状态下把 store 身份纳入指纹。
  - **策略级缓存在换市场后仍然存活**（`691df2f`）：1D 策略把因子面板/标签/归因输入缓存在模块级字典里，键是市场身份；长驻进程（测试套件、研究会话）里上一份市场的条目可能被隧道这一份复用，导致 paper 回放拿到不可用的面板、整段不决策、零成交。进入离线市场时现在会显式清空这些缓存。
  - 顺带：`ShadowBroker._order_size_price` 在没有任何限价记录时回退到执行参考价（此前会拒绝折算，把“缺限价”变成静默跳过下单，不符合该 Broker 契约）；`test_review_regressions.py` 的四个尺寸契约用例因此恢复通过。
- 影响面确认：`tests/unit/quantide/service` + `strategies` + `ground_truth/datasets` 全过；e2e 分组 `test_v05_30m_ledger.py` + `paper` **34 passed**，`strategy_discovery` + `strategy_v2` + `test_v05_research_cli_skill.py` **58 passed**。

- 本轮新增/更新测试：`test_strategy_parity.py` 13 项（一致性比较单元 + 三策略逐笔一致 + 三策略 Shadow 证据，后者同时断言同一窗口的一致性回放逐笔相同）、`test_strategy_timing_budget.py` 1 项（实测 p95）、`test_intraday_labels.py` 新增 purge 时区回归 1 项、`test_calendar.py` 新增布尔/整数 `is_open` 与样本日历可加载 3 项。

## 2026-11-24 13:50 全量回归通过
- 状态：完成
- 提交：`48a06ef` fix(strategies): reset the execution clock when the market changes（前序 `bb22ec2`、`691df2f`、`784bf87`、`631ff3a`、`c0d1e9a`）
- 检查：`tests/unit` + `tests/ground_truth` + `tests/quality` **6087 passed, 3 skipped**（631 秒，标准离线参数，零失败）；`check_quality` 四项 PASS；`mypy quantide` 460 文件无错；`--check-layout` 通过；`git diff --check` 干净。
- 新增确认：`execution_clock` 会把第一次见到的交易日集合永久记忆，而实盘策略正是用它判断“今天能否决策”；同进程先加载过别的日历（测试夹具、上一份市场）就会静默禁止 paper 回放决策。进入离线市场时现在会清空该记忆，1D 一致性/Shadow 两个用例在全量顺序下稳定通过。
- e2e 受影响分组：`test_v05_30m_ledger.py` + `paper` + `strategy_discovery` + `strategy_v2` **90 passed**。
- 待维护者：既有 e2e 失败仍为 `strategy_example/test_dual_ma.py` ×2（滑点）与 `test_ai_studio_closed_loop.py` ×2（因子风洞超时，基线同样失败），均与本轮无关。

## 2026-11-24 18:30 AC 逐条核对（AC-5201~5228 / AC-5301~5327）与缺口补齐

- 状态：完成（核对）+ 进行中（剩余缺口）
- 提交：`2412a14` feat(ai): give the data-provider and strategy workshops their own tool sets；`6a2aac3` feat(web): let the studio page open any of the three workbench kinds；`2e5c2c4` test(e2e): pin the Skill's provider loop and both workshop journeys；`6239d6e` feat(data): isolate the provider wind tunnel and reject hard-coded answers；`893bd94` feat(wizard): download the chosen 30-minute window after core initialization
- 检查：全量 `tests/unit` + `tests/ground_truth` + `tests/quality` **6186 passed, 3 skipped**（661 秒，标准离线参数，零失败）；`check_quality` 四项 PASS；`mypy quantide` 470 文件无错；`mkdocs build --strict` 通过；`--check-layout` 通过；`git diff --check` 干净；提交经 pre-commit（无 `--no-verify`）。
- 新增测试：`test_static_scan.py` 9 项、`test_error_codes.py` 7 项、`test_minute30_plan.py` 8 项、`test_ai_workbench.py` 10 项、`test_ai_provider_tools.py 17 项、`test_ai_strategy_tools.py` 12 项、`test_strategy_reports.py` 6 项、`test_readiness.py` +4 项、`test_provider_cli.py` +2 项、`test_init_wizard.py` +3 项、`test_ai_pages.py` +3 项、`tests/e2e/test_v05_provider_workshop.py` 3 项。
- 新增抑制检查：`git diff 7b119df..HEAD | grep -E "noqa|type: ignore|pragma: no cover"` 只有 1 处**删除**（`ai_factor_tools.py` 原有的 `# pragma: no cover` 随旧 `_smoke_check` 一起移除），新增 0 处。

### AC 核对表（002）

| AC | 绑定测试（文件::用例） | 层次 | 判定 |
| --- | --- | --- | --- |
| AC-5201 | `test_ports.py::test_undeclared_dataset_is_not_supported`、`::test_undeclared_market_is_not_supported`、`::test_none_result_becomes_typed_empty_frame` | unit | 已覆盖（退出码 2 由 `test_provider_cli.py::test_init_rejects_unknown_dataset` 钉住） |
| AC-5202 | `test_wind_tunnel.py::test_missing_core_datasets_reports_gaps`、`test_registry.py::test_different_markets_are_independent` | unit | 已覆盖（无 e2e；AC 未要求） |
| AC-5203 | `tests/ground_truth/datasets/test_schema_oracles.py::test_missing_semantics_verdict`、`test_builtin.py::test_tushare_limit_missing_value_is_null_not_zero`、`::test_tushare_adjust_missing_value_is_null_not_one`、`test_store.py::test_merge_daily_*` | gt + unit | 已覆盖 |
| AC-5204 | `test_wind_tunnel.py::test_volume_in_shares_is_fail`、`::test_price_rounding_is_fail_with_hint`、`test_compare.py::test_tolerance_boundaries`、`test_validation.py::test_extra_columns_are_allowed` | unit | 已覆盖（“万元当千元”只有 hint 常量，无独立 FAIL 用例——**部分覆盖**） |
| AC-5205 | `test_schema_oracles.py::test_securities_on_matches_hand_calculated_interval` | gt | **部分覆盖**：oracle 是测试内参考实现，生产侧没有 `securities_on` 入口 |
| AC-5206 | `test_schema_oracles.py::test_minute_slots_match_eight_closed_bars`、`::test_market_code_mapping_is_bijective`、`test_builtin.py::test_baostock_slots_skip_lunch_break` | gt + unit | 已覆盖（提前收盘 `close_time` 只有 Tushare 空值断言） |
| AC-5207 | `test_provider_cli.py::test_discovery_skips_broken_files`、`::test_source_checkout_provider_dir_is_rejected` | unit | 已覆盖（缺 `InvalidMetadata`/`DuplicateProviderId` 的独立用例——**部分覆盖**） |
| AC-5208 | `test_provider_cli.py::test_register_refuses_non_pass`、`::test_check_rejects_modified_source_as_stale_in_listing`、`test_registry.py::test_stale_detects_source_change` | unit | 已覆盖 |
| AC-5209 | `test_registry.py::test_enable_key_is_single_market`、`::test_replacing_a_provider_writes_history`、`::test_different_markets_are_independent` | unit | 已覆盖 |
| AC-5210 | `test_wind_tunnel.py::test_insufficient_coverage_is_inconclusive`、`::test_missing_required_case_is_inconclusive`、`::test_calendar_uses_its_own_lower_floor` | unit | 已覆盖 |
| AC-5211 | `test_wind_tunnel.py::test_price_rounding_is_fail_with_hint`、`::test_volume_in_shares_is_fail`、`test_compare.py::test_rounding_hint_for_close_prices` | unit | **部分覆盖**：四类坏 Provider 中“当前快照回填 ST”现由 `test_provider_cli.py::test_check_rejects_a_provider_that_reads_the_sample_path` + 工作台 e2e 覆盖；仍无“缺失填 0”端到端 Provider |
| AC-5212 | `test_compare.py::test_adjust_is_compared_by_sign_only` | unit | 已覆盖 |
| AC-5213 | **新增** `test_static_scan.py`（9 项）、`test_provider_cli.py::test_check_rejects_a_provider_that_reads_the_sample_path`、`::test_check_runs_isolated_when_asked` | unit | 本轮补齐（原先缺失：无 static scan、Provider 在主进程执行） |
| AC-5214 | `test_samples.py::test_install_is_idempotent`、`::test_failed_install_leaves_no_staging`、`::test_tampered_file_fails_verification` | unit | 已覆盖 |
| AC-5215 | `test_samples.py::test_recent_cases_cover_the_required_set`、`::test_history_cases_cover_the_required_set`、`::test_every_file_is_within_the_size_budget` | unit | 已覆盖（`suspended_listing` 按 D-17 收窄） |
| AC-5216 | `test_provider_cli.py::test_json_output_has_no_nan`、`::test_enable_rejects_interval_mismatch`、`::test_provider_enable_unknown_is_rejected` | unit | **部分覆盖**：`not_supported`→2 与 `schema_mismatch`→3 的 CLI 入口未各有一条用例；本轮补了 `_provider_error` 的九类映射（`test_error_codes.py`） |
| AC-5217 | **新增** `test_ai_provider_tools.py`（17 项）、`test_ai_workbench.py`（10 项）、`tests/e2e/test_v05_provider_workshop.py::test_web_provider_studio_closed_loop_with_mock_model` | unit + e2e | 本轮补齐 |
| AC-5218 | **新增** `test_minute30_plan.py`（8 项）、`test_init_wizard.py::test_run_data_sync_downloads_the_example_pool_after_core_init`、`::test_a_failing_minute_download_does_not_undo_core_initialization`、`test_minute30_wizard.py`（7 项） | unit | 本轮补齐后端；`all_shsz` 仍是向导侧解析、wire 到 SyncParams，**未做**“后台任务页展示剩余预算/进度”的独立 UI 断言 |
| AC-5219 | **新增** `tests/e2e/test_v05_provider_workshop.py::test_skill_closed_loop_init_check_fix_register_sync` | e2e | 本轮补齐 |
| AC-5220 | `test_store.py::test_write_aux_*` / `::test_merge_daily_*`（7 项）、`test_builtin.py::test_baostock_declares_only_30m_and_no_limit` | unit | 已覆盖 |
| AC-5221 | **新增** `test_readiness.py::test_require_strategy_ready_*`（4 项）；`backtest_run_payload` 已接线 | unit | 本轮补齐（原先 `check_readiness` 无调用方） |
| AC-5222 | `test_provider_panel.py`（11 项） | unit | **部分覆盖**：`tests/e2e/web/` 没有数据源页的启用/替换闭环（test-plan 的 L3b 要求） |
| AC-5223 | 全量门禁 | gates | 已覆盖（本轮结束跑全量后确认） |
| AC-5225 | `test_builtin.py` 19 项（映射/单位/时区）、`::test_tushare_capabilities_cover_six_core_datasets` | unit | **部分覆盖**：内置 Provider 跑完整 L1/L2/L3 得 PASS 的用例仍缺（现有 19 项是映射单测） |
| AC-5226 | **新增** `test_error_codes.py`（7 项） | unit | 本轮补齐（并修正 `schema_mismatch` 误判 4） |
| AC-5227 | `test_provider_sync.py`（9 项，含 `not_enabled`、未注册/STALE 拒绝、幂等） | unit | 已覆盖（`security_list`/`calendar` 的 `--start/--end` 只过滤返回行一条**缺失**） |
| AC-5228 | `mkdocs build --strict`、`mkdocs.yml` 收录 | doc gate | 已覆盖（无自动化零警告断言，靠严格构建） |

### AC 核对表（003）

| AC | 绑定测试 | 层次 | 判定 |
| --- | --- | --- | --- |
| AC-5301 | `test_strategy_cli.py::test_template_names_cover_the_six_templates`、改名 grep | unit + gate | 已覆盖（`STRATEGY_ID` 按 D-23 用类名，与 AC 文字的 snake_case 不一致——**待维护者**，见下） |
| AC-5302 | 同上 + `test_strategy_cli.py::test_list_reports_every_strategy_as_unverified` | unit | **部分覆盖**：`strategy list` 返回的是类名，不是 AC 写的 `lightgbm_1d/30m/1m` |
| AC-5303 | `test_lightgbm_30m.py::test_decides_once_per_closed_slot_and_never_on_a_forming_bar` | unit | 已覆盖 |
| AC-5304 | `test_lightgbm_30m.py::test_top_k_limits_the_target_set` | unit | 已覆盖 |
| AC-5305 | `tests/ground_truth/datasets/test_intraday_labels.py`（12 项）、`test_lightgbm_30m.py::test_labels_come_from_the_t_plus_one_contract` | gt + unit | 已覆盖 |
| AC-5306 | `test_intraday_labels.py::test_label_is_null_when_exit_bar_open_is_missing`、`MUT-5307` | gt + mutation | 已覆盖 |
| AC-5307 | `test_schema_oracles.py`、`test_builtin.py` 30m 映射 | gt + unit | **部分覆盖**：L3“30 分钟聚合与日线一致”在 `wind_tunnel.py` 中未实现（规格写明初期为警告级） |
| AC-5308 | `test_intraday_labels.py::test_availability_*`、`test_strategy_engine.py::test_replay_accepts_a_next_day_sell` | gt + unit | 已覆盖 |
| AC-5309 | `test_strategy_engine_tunnel.py::test_overselling_at_fill_time_fails_the_account_check`、`MUT-5302` | unit + mutation | 已覆盖 |
| AC-5310 | `test_strategy_engine.py::test_reduce_orders_keeps_unfilled_intents` | unit | **部分覆盖**：涨停买入/跌停卖出/限价缺失的独立用例缺失 |
| AC-5311 | `test_strategy_engine.py::test_perturbation_only_touches_bars_after_the_cutoff`、`test_minute_factors.py::test_alignment_never_leaks_the_same_day_value` | unit + gt | 已覆盖 |
| AC-5312 | `test_intraday_labels.py::test_purge_keeps_only_matured_exits`、`::test_purge_compares_an_aware_decision_time_on_the_exchange_clock` | gt | 已覆盖 |
| AC-5313 | `test_readiness.py::test_require_strategy_ready_*` | unit | **部分覆盖**：`LightGBM1DStrategy` 本身仍未声明 `REQUIRED_DATASETS` |
| AC-5314 | `test_lightgbm_1m.py`（8 项）、`tests/ground_truth/datasets/test_monthly_rank.py`（16 项） | unit + gt | 已覆盖 |
| AC-5315 | `test_minute_factors.py::test_daily_factors_align_from_the_next_session_only` | gt | **部分覆盖**：`CROSS_INTERVAL_SAMPLING` 常量与“1d 策略引用 30m 因子即拒绝”的注册检查未实现 |
| AC-5316 | `test_strategy_wind_tunnel.py::test_zero_trade_smoke_is_inconclusive`、`test_strategy_engine_tunnel.py::test_every_builtin_ml_strategy_passes_the_real_tunnel` | unit | 已覆盖 |
| AC-5317 | `test_strategy_wind_tunnel.py::test_badge_is_stale_when_fingerprint_moves`、`test_strategy_engine.py::test_perturbation_*` | unit | 已覆盖 |
| AC-5318 | `test_strategy_wind_tunnel.py::test_simulation_gate_blocks_every_non_pass`、`MUT-5306` | unit + mutation | 已覆盖（回测页徽章标注：`strategy_report_views.py` 有渲染，无独立测试） |
| AC-5319 | **新增** `test_ai_strategy_tools.py`（12 项）、`test_ai_workbench.py::test_strategy_session_uses_the_strategy_tool_set`、`tests/e2e/test_v05_provider_workshop.py::test_web_strategy_studio_closed_loop_with_mock_model` | unit + e2e | 本轮补齐 |
| AC-5320 | `test_strategy_cli.py::test_check_output_is_strict_json`、Skill 文件 | unit + doc | 已覆盖 |
| AC-5321 | 全量门禁 | gates | 已覆盖 |
| AC-5322 | `test_strategy_timing_budget.py::test_single_slot_p95_is_inside_the_budget` | unit | 已覆盖 |
| AC-5323 | `test_minute_factors.py`（9 项） | gt | **部分覆盖**：五个 30m 因子是纯函数，未注册成 `FactorPlugin`，因此没有“通过因子风洞 30m 路径”的用例 |
| AC-5324 | `test_lightgbm_30m.py::test_contract_declares_30m_and_the_full_dataset_set`、`test_lightgbm_1m.py::test_required_datasets_are_declared` | unit | 已覆盖（日线每 20 交易日/750 日的默认值无独立断言） |
| AC-5325 | 跨周期消融/SHAP | — | **缺失**：无跨周期因子子集消融与“预设记录来源周期”的用例 |
| AC-5326 | `test_strategy_parity.py::test_each_ml_strategy_has_shadow_run_evidence`、`test_shadow_30m_ml.py::test_restart_continues_without_re_filling_or_skipping` | unit | 已覆盖 |
| AC-5327 | `test_strategy_parity.py::test_the_three_ml_strategies_fill_identically_in_backtest_and_paper` | unit | 已覆盖 |
| AC-5322/5321 | 见上 | — | — |

### 本轮发现并记录的真实缺陷

- **样本集不满足 `bars:1d` 的必测 case**：`bars:1d` 的 `case` 取值为 `ipo_first_day/limit_20pct/limit_30pct/normal/resumed/suspended`，既没有 `ex_dividend` 行，`ipo_first_day` 也只有北交所一行。而 `REQUIRED_CASES["bars:1d"]` 对任意市场都要求 `ex_dividend` 与 `ipo_first_day`，于是**任何沪深 `bars:1d` Provider 都会永久 `INCONCLUSIVE`**（实测：正确返回样本的 Provider 得到 `L2.sample INCONCLUSIVE 缺少关键 case：ex_dividend, ipo_first_day`）。本轮未擅自改样本或改检查表（两者都在 002 已定稿契约内），记为待维护者；e2e 与工作台用例改用 `st_status` 数据集，它可正常 `PASS`。

### 未做/待维护者

1. 上述 `bars:1d` 样本 case 缺口：修法二选一——补样本行并升 `sample_version`，或按市场裁剪 `REQUIRED_CASES`。两者都改已定稿契约，等维护者定。
2. AC-5301/5302 的 `STRATEGY_ID` 命名：AC 文写 snake_case，D-23 决定用类名。属既有已定稿冲突。
3. AC-5222 数据源页 e2e、AC-5225 内置 Provider 完整风洞、AC-5310 涨跌停用例、AC-5315 跨周期注册表、AC-5325 跨周期消融、AC-5307 30m 聚合 L3 —— 仍缺。

### 本轮回归中发现并修掉的自身缺陷

- **MUT-5007 失效**：工作台重构把 `_validate_target` 折进共享的 `target_path`，而变异用例仍在打补丁那个已删除的名字，用例从 KILLED 变成 ERROR。改为禁用因子工具实际解析的 `target_path` 绑定后重新 KILLED（`c73993a`）。
- **新增两处抑制**：共享冒烟函数带了 `pragma: no cover`、静态扫描用了 `type: ignore`。全部移除（`e938a23`）：预算导入失败改为直接抛出（环境问题本就由调用方报告），AST 节点改为显式类型收窄。
- **30 分钟进度覆盖核心状态**：把 30 分钟下载接进向导后，它的进度回调会把核心管线刚写的“初始化完成”覆盖成“正在同步数据”。改为独立的 `minute30_progress` / `minute30_error` 键。

### e2e 结果（与本次改动相关）

- `tests/e2e/test_v05_provider_workshop.py`（新增 3 项）**3 passed**。
- `tests/e2e/web/test_init_wizard_flow.py` **4 passed**、`test_init_wizard_data_sources.py` + `test_system_settings_flow.py` + `test_directories_settings.py` **14 passed**。
- `tests/e2e/strategy_discovery` + `strategy_v2` + `strategy_example` + `test_v05_30m_ledger.py` **62 passed / 2 failed**，失败是既有 `strategy_example/test_dual_ma.py` 两项。
- `tests/e2e/web/test_ai_studio_closed_loop.py` **3 passed / 2 failed**。这两项在 `7b119df` 的临时 worktree 上复跑**同样失败**，确认既有、与本次内核重构无关（工作台重构保留了因子路径的全部接缝）。

## 2026-11-24 20:55 样本集 v2：补齐 bars:1d 的沪深 case

- 状态：完成（主体）；两项北交所-cell 待维护者
- 提交：见本轮提交列表
- 检查：全量 `tests/unit` + `tests/ground_truth` + `tests/quality` **6194 passed, 3 skipped**（644 秒，标准离线参数，零失败）；`check_quality` 四项 PASS；`mypy quantide` 470 文件无错；`mkdocs build --strict` 通过；`--check-layout` 通过；`git diff --check` 干净；`tests/e2e/test_v05_provider_workshop.py` 3 passed。
- 新增测试：`test_sample_case_coverage.py` 7 项（沪深 `bars:1d` 现判 PASS、逐格核对 §3.4、北交所判定不变、北交所停牌是唯一已知缺口）。
- 抑制自查：本轮新增 0 处 `noqa`/`type: ignore`/`pragma: no cover`；token 未出现在 diff、测试、日志或文档中（已用明文 grep 全仓库校验）。
- 决定：`D-36` 样本集原地升级到 v2，v0.6 前不考虑升级（维护者指示）。

### 补了哪些 case（全部取自真实来源）

| 数据集 | 标的 | 日期/窗口 | 来源接口 | 补的 case |
| --- | --- | --- | --- | --- |
| `bars:1d` | 600519.SH / 600036.SH / 000001.SZ / 300750.SZ | 各自真实除权日（如 600519.SH 2024-06-19、000001.SZ 2024-06-14） | Tushare `dividend.ex_date`（`div_proc=实施`）与当日 `daily` | `ex_dividend`（沪深各至少一条；v1 只在 `adj_factor` 有） |
| `bars:1d` | 688717.SH（艾罗能源，2024-01-03 上市） | 2024-01-03..01-31 | Tushare `stock_basic.list_date` + `daily` | `ipo_first_day`（SH） |
| `bars:1d` | 001387.SZ（雪祺电气，2024-01-11 上市） | 2024-01-11..01-31 | 同上 | `ipo_first_day`（SZ） |
| `bars:1d` | 000040.SZ / 600647.SH | 2024-05-06..07-10 / 2024-05-06..06-05 | **BaoStock** `query_history_k_data_plus(frequency=d)` 的 `tradestatus=0` 行 | `suspended` / `resumed`（SH 与 SZ 各一对；v1 只有 SZ） |
| `bars:30m` | 600647.SH / 000040.SZ | 2024-05-06 / 2024-07-10 | BaoStock 30m（零价零量槽位） | `suspended`（v1 完全没有） |
| `calendar` | SSE/SZSE/**BSE** | 与 v1 相同的窗口 | Tushare `trade_cal`（BSE 用 SSE 会话日历，交易所代码为数据集必填） | BJ 的 `holiday_edge`（v1 完全没有 BSE 行） |
| `security_list` | 603603.SH（退博天，2024-04-25 退市）、920680.BJ（广道退）、920496.BJ 等 | — | Tushare `stock_basic` | SH 与 BJ 的 `delisting_period`、`delisted`；行数补到 20（L2 下限） |
| `st_status` | 2025-10-15 快照 | — | Tushare `stock_st` | BJ 的 `st_on`（v1 的探针日期里北交所没有 ST） |
| `security_history` | 600690.SH（青岛海尔→海尔智家 2019）、000562.SZ→000166.SZ、920163.BJ（方大股份→方大新材）、000617.SZ 等 | — | Tushare `namechange` | SH 的 `rename`、SZ 与 BJ 的 `code_change`、BJ 的 `rename`/`st_off` |

同时修正了 v1 样本里**供应商根本不会给出的值**（它们会让诚实的 Provider 在 L2 上永远失败）：`calendar.close_time`/`is_early_close`/`next_trade_date` 改为 NULL（Tushare `trade_cal` 没有这些列），`limit_price.limit_type` 改为 NULL（`stk_limit` 没有该列）。这两处不是"补 case"，而是把样本改成与真实接口一致的形状。

### case 覆盖核对表（§3.4 × 可能声明的市场）

逐格核对脚本按 `_required_cases()`（生产逻辑）跑，覆盖 `SH` / `SZ` / `BJ` / `SH+SZ` / `SH+SZ+BJ` 五种声明组合：

- `calendar`：5/5 组合全命中。
- `security_list`：5/5 全命中。
- `bars:1d`：**SH、SZ、SH+SZ、SH+SZ+BJ 全命中**（修复前 SH 与 SZ 永远缺 `ex_dividend`+`ipo_first_day`）；仅 `BJ` 单市场缺 `suspended`/`resumed`。
- `bars:30m`：SH、SH+SZ 全命中；`BJ` 缺 `lunch_edge`/`suspended`。
- `st_status`、`limit_price`、`adj_factor`、`security_history`：5/5 全命中。

### 仍未解决（待维护者）

1. **`bars:1d` × 仅北交所：缺 `suspended`/`resumed`。** Tushare `daily` 对停牌日**完全不返回行**（已用 `suspend_d` 对 000040.SZ / 600647.SH / 920690.BJ 逐一核对：停牌日 `daily` 无行），而 BaoStock 没有北交所覆盖，因此这条北交所停牌 bar 无法在不伪造的前提下写入（D-17）。沪深同两个 case 已由 BaoStock `tradestatus` 真实补上。
2. **`bars:30m` × 北交所：缺 `lunch_edge`/`suspended`。** BaoStock 的能力声明本身只覆盖沪深（`BAOSTOCK_CAPABILITIES` 的 `markets=("SH","SZ")`），所以"声明 BJ 的 30m Provider"这一格在当前数据源下不可达。
3. **AC-5225 的"内置 Provider 离线完整风洞得 PASS"仍不成立**：录制的 Tushare 夹具可以让 6 个核心数据集逐项通过，但 `bars:1d` 的必测 case 含 `suspended`/`resumed`，而内置 Tushare 适配器**结构上**产不出这两个 case（同上第 1 点）；BaoStock 内置只声明 30m。要么把内置日线适配器改为从 `suspend_d` 合成停牌行，要么把这两个 case 从"任意市场必测"里按数据源能力裁剪——两者都改已定稿契约或内置 Provider 的行为，本轮不擅自决定。
4. `security_history` 的 `suspended_listing` 仍不写入（D-17 依旧成立：Tushare `namechange` 的 `change_reason` 枚举里没有"暂停上市"，已对 120 个退市/暂停标的核对）。代码侧已把 `wind_tunnel.REQUIRED_CASES["security_history"]` 收敛到 §3.4 表里的 `rename`/`code_change` 两项（原先多列了 `suspended_listing`，与表冲突）。
