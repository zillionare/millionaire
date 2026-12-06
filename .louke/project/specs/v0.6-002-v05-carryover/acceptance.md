# v0.5 遗留事项收尾 — 验收标准（Acceptance Criteria）

- **Spec ID**：`v0.6-002-v05-carryover`
- **状态**：`Draft for implementation`（2026-12-03 维护者确认转入实现）。以下 AC 为待实现合同，不是现有测试结果；完成的条目须在本表追加判定依据，不得静默消失。
- **规范来源**：[主规格](spec.md)、[接口契约](interfaces.md)、[测试计划](test-plan.md)。
- **编号**：`AC-6001` ～ `AC-6013`，与 `v0.5-001`（AC-5001～5028）、`v0.5-002`（AC-5201～5228）、`v0.5-003`（AC-5301～5327）、`v0.6-001`（AC-5101～5121）均不重叠。

## 1. 验收总表

| AC 编号 | 对应需求 | 来源 | 验收判定标准 |
| --- | --- | --- | --- |
| AC-6001 | FR-6001 | N-1 | 30m `cheat_on_close` 回测使用最终收盘价，仿真/实盘机制使用收盘前 n 分钟可见的 forming bar。用两者导致相反决策的固定输入，分别断言输入、决策、下单时间；影子按对应模式比较，未闭合行情不触发历史回放。`next_open` 各模式均用已闭合信号 bar，下一可交易开盘才下单。不得绕过社区版实盘门禁。 |
| AC-6002 | FR-6001 | N-1 | `cheat_on_close_lead_minutes` 对 30m 策略的 1..29 校验真实生效：n=30 及以上必须拒绝并给出原因；n 在范围内时，决策时点正确落在最后一个 30m 槛位内。 |
| AC-6003 | FR-6002 | D-40 | `LightGBM1MStrategy` 可通过预设选用任意 1d 内置/插件因子，按月末采样对齐；未声明 `SUPPORTS_FEATURE_SELECTION` 的策略尝试保存因子预设时被 `validate_preset` 拒绝；不指定预设时默认因子集合与现状一致，既有金标准测试不受影响。 |
| AC-6004 | FR-6003 | D-41 | 对同一策略的跨周期因子子集消融可执行并产出对比报告；两次相同输入的 SHAP 解释逐值一致（允许浮点误差范围内）。 |
| AC-6005 | FR-6004 | AC-5323 | 5 个内置 30m 因子均注册为 `FactorPlugin` 并被 `discover_factor_plugins` 发现；因子风洞对这 5 个因子的 30m 路径产出五态徽章；`test_minute_factors.py` 现有 9 项金标准断言全部保持通过。 |
| AC-6006 | FR-6005 | R-03 Step 2 | 新增的独立进程/会话对照逻辑中，执行 Provider 代码的进程/会话不可访问比对函数与样本读取函数的引用；构造一个仅依赖 Step 1 AST 扫描漏判的用例（如故意绕过静态扫描的 Provider），必须被 Step 2 的独立对照拦下。 |
| AC-6007 | FR-6006 | AC-5218 | `all_shsz` 后台任务界面展示 BaoStock 用量信息（剩余预算或"无法展示"的明确说明之一）；不得展示伪造或误导性的精确数字。 |
| AC-6008 | FR-6007 | D-49 | `quantide/` 包内不存在 `dev_stubs_enabled()` 相关分支，`quantide/config/dev_stubs.py` 已移除或不再被生产代码 import；独立开发启动脚本可复现原 stub 模式的开发态验证能力（本地网关 stub + Tushare fixture 替换）。 |
| AC-6009 | FR-6008 | 第二轮审查 P1 | 用结构损坏的 `registry.json` 分别触发：`readiness` 就绪检查、初始化向导 Provider 选择步骤、`provider_sync` 同步命令；三处均返回结构化错误或缺口报告，不出现未分类异常、页面 500 或命令非正常崩溃。 |
| AC-6010 | FR-6009 | 第二轮审查 P1 | `_protected_fingerprints` 的异常捕获范围收紧为仅 `ImportError`；构造一个非 `ImportError` 的异常场景，断言该异常被记录（日志中可见）而不是被静默吞掉。 |
| AC-6011 | FR-6010 | 第二轮审查 P2 | 构造一份损坏的风洞记录文件，访问因子选择器页面不返回 500，而是展示"记录损坏，无法显示验证状态"一类提示；门禁路径（`resolve_feature_selection`）在同样的损坏输入下仍然失败即拒绝，不受本条影响。 |
| AC-6012 | FR-6011 | R-05 实盘半边 | 核实并记录社区版所有部署入口（Web、CLI、AI 工具）在尝试实盘部署时均经过 `require_live_trading()` 校验且被拒绝；若发现任何绕过路径，必须堵住并补测试；相关文档明确写出这是设计决定。 |
| AC-6013 | FR-6012 | RELEASE-NOTES 遗留 | 回测与仿真的滑点后成交价均按最小价位取整；取整前后回测与仿真的一致性测试仍然通过；更新的金标准测试期望值与新取整规则吻合。 |

*(FR-6013 停牌判定多信号为评估类条目，不强制产出代码变更，验收以“评估结论是否记录在 `interfaces.md` 或 DECISIONS 中”为准，不单独编号。)*

**AC-6009 已独立验收（2026-12-03，`codex/v06-002-v05-carryover`）**：对结构损坏的临时 `providers/registry.json`，readiness 返回 `provider_registry_corrupt` 缺口；初始化向导在进入数据源选择、切换数据源后均显示可读的修复提示；`provider sync --json` 返回结构化错误、退出码 2。损坏文件保持原样，缺失或正常登记不误报。定向复验 7 项通过，含真实 HTTP 服务子进程。复验节点见 `tests/e2e/web/test_init_wizard_data_sources.py`、`tests/unit/quantide/data/datasets/test_readiness.py` 和 `tests/unit/quantide/data/datasets/test_provider_cli.py`；筛选表达式为 `provider_registry_corruption or healthy_provider_registry or corrupt_registry`。

**AC-6010 已独立验收（2026-12-03，`codex/v06-002-v05-carryover`）**：运行时指纹枚举异常、持久化登记截断、保护字段或集合元素结构损坏时，报告照常保存并记录警告，跳过本轮裁剪。用真实磁盘报告复验三种损坏输入，旧部署指纹一直保留；修好登记后恢复到 32 个近期指纹加 1 个部署指纹。`test_strategy_reports.py` 与 `test_r05_restart_gate.py` 合计 31 项通过。

**AC-6005 已在因子专线独立验收（2026-12-03，待联合回归）**：空外部目录中五项内置插件各发现一次；五项真实 30m 风洞报告保存后，徽章从 `UNVERIFIED` 变为 `INCONCLUSIVE`（冷/热隔离证据不足，不计作 PASS）。发现、摘要稳定性及原 9 项数值金标准共 43 项通过。见 `test_minute_plugin_discovery.py::test_30m_wind_tunnel_never_fails_a_builtin` 及 `tests/ground_truth/datasets/test_minute_factors.py`。

**AC-6011 已独立验收（2026-12-03）**：真实临时 profile 中的损坏记录不会导致因子选择器 500，页面显示未知及修复提示，执行门禁对同一输入仍拒绝；记录字节不变。展示专项和真实 HTTP/独立门禁进程共 9 项通过，见 `test_factor_picker_corruption_page.py::test_corrupt_records_degrade_the_real_picker_page_and_gate`。

**AC-6012 已在 `002` 主工作树独立验收（2026-12-03，待联合回归）**：实盘运行模式在启动和恢复时统一校验，CE 拒绝实盘部署，已保存的实盘运行配置标记为 `blocked`（`edition`）；CLI 和 AI 不提供实盘部署入口。门禁与发行版边界专项 44 项通过，另复跑 `tests/e2e/test_paper.py::test_paper_journey_promotes_backtest_and_blocks_live_mode_in_ce`，实盘 HTTP 路由返回拒绝，仿真路径保持可用。未连接真实账户。

**AC-6003 已在因子专线独立验收（2026-12-03，待联合回归）**：1M 预设中的日线内置和用户因子进入实际模型；无预设仍用原月线特征。真实交易日历下，2024-02-20 不采样、不生成新月末意图，到期旧意图仍执行；2024-02-29 采样当日固定预期 20%，新意图于次一交易日开盘执行。月末专项、原金标准及向导回归共 79 项通过；见 `tests/unit/quantide/strategies/example/test_lightgbm_1m_real_month_end.py` 等。

**AC-6004 已在因子专线独立验收（2026-12-04，待联合回归）**：内置 LightGBM 30m 的 `next_open` 严格 CLI 消融对同一物化快照只移除日线因子；之前已核对两侧实际打分模型的槽位 TreeSHAP、重复运行逐值一致及覆盖上限。真实 CLI 完成后可从两个运行各自的 `/strategy/backtest/{portfolio_id}` 只读查看同一实验，基线/变体标签与因子一致；部分覆盖和不可用各显示其实际状态。最终独立复跑 15 项通过；额外改写角色、损坏一侧类型、复制两侧 run ID 时，异常块均隐藏，另一记录仍可读。证据：`/private/tmp/millionaire/64ee9db29116/ac6004-report-reaccept.6Xnaqj/`（`tests.xml`、`binding-oracle.json`）。

**AC-6002 已在成交一致性专线独立验收（2026-12-04，待联合回归）**：内置 30m 策略的真实仿真与回测计划逐值接受 1..29，常规交易日的窗口从 14:59 到 14:31，省略参数为 14:57；窗口前一秒和收盘时不触发仿真决策。0、负数、30、31 拒绝并说明 1..29。仿真准入、回放、提交屏障与时刻等 114 项通过；纸面隔离场景在 14:57 用 forming 选择 `000001.SZ`，委托随后以当时 9.35 报价成交，15:00 不重复下单。独立全范围反例和结果：`ac6001-paper-independent.1dx3zP/lead-oracle.json`、`tests.xml`（成交专线仓外产物目录）。AC-6001 的影子真实入口与 `next_open` 跨模式对照另验。

**AC-6007 已在 `002` 主树独立验收（2026-12-04，待联合回归）**：向导选择 `all_shsz` 后，在实际下载页、SSE 和数据源页可区分主初始化完成、30 分钟线后台仍在下载与后台下载已完成；`none` 不报有任务。本机用量记录来自本地计数，不冒充远端余额。用限额为 1 的真实本地记账器消耗一次后展示今日已用 1 次，45000 明确为代码默认值；非法 UTF-8 与 FIFO 均及时降级。独立复验 40 项通过，证据 `ac6007-lifecycle-reaccept.Yyf1jT/tests.xml` 和 `oracle.json`（主树仓外产物目录）。

**AC-6008 已在两树的专项联合快照独立验收（2026-12-04）**：`ac6008-joint-clean` 使用主树向导改动、因子树开发启动器及非向导清理，CLI 只应用移除 `--stub` 的差异。主审核对快照文件哈希，确认其中的 `quantide/` 已无旧模块及其开关调用；普通 `DualMAStrategy` 离线 CLI 回测返回 OK、portfolio_id 和 16 个净值点。启动器/fixture 网关、向导 `all_shsz` 和 CLI 定向复跑 18 项通过。证据：`/private/tmp/millionaire/64ee9db29116/ac6008-clean-independent.aTzBNL/`。范围是 AC-6008 行为验收；删除和增量的取用清单见因子树 `AC6008-JOINT-SNAPSHOT.md`，源树尚未合并，含 AC-6004 的最终组合仍须回归。

## 2. 阻断判定原则

**AC-6013 独立验收通过（2026-12-04，日线、分钟回测及仿真三端）**：判断涨停禁买、跌停禁卖，使用撮合时可见的市场参考价。涨停 10.00、参考价 9.90、买单限价 10.00 时，无滑点以 9.90 成交；1% 滑点取整恰到 10.00 时允许以 10.00 成交；参考价本身为 10.00 时拒绝买入。卖出对称，实际成交价仍受委托限价和有效日价格带约束。主审从 `8640041d` 顺序重放三份补丁，以手算价格核对临时 SQLite 成交记录：修复前 6 个边界反例失败，修复后定向回归 75 项通过；采纳到 parity 工作树后连同更新的原等号用例，74 项通过。两套回归不累加计数。证据：`ac6013-final-review.F6eNnE/{red,green,parity}.xml`。最终组合回归另验。

**AC-6006 已在因子专线独立验收（2026-12-04，待全功能联合回归）**：14 项专项通过。另用独立进程运行 `python -m quantide.cli provider check … --json`，正常沪深 fixture 得 `0/PASS`，普通成交量单位错误通过静态检查后被样本对照判 `3/FAIL`，差异字段为 `volume`。产出进程加载 Provider、未加载样本与比较模块；比较进程加载样本与比较模块、未加载 Provider。独立复验同市场同周期的两个日期窗口得到两个不同键和文件；齐全可比较，缺一份或重复一份均拒绝。证据：`ac6006-final-reaccept.BA1q1l/` 下的 `tests.xml`、`oracle.json`、两份 CLI JSON 和子进程记录。本项验收应用层职责隔离，不作操作系统沙箱保证。

**AC-6001 离线适配复验（2026-12-04，不新增计数）**：成交专线共 35 项通过（回测、仿真、影子、next_open 与离线 live 会话）。在记录型 adapter 上，14:56:59 无提交，14:57 选 `000001.SZ` 并提交一次，同刻重复回调及 15:00 均不重发。这里的 live runtime 由测试使用 paper resolver 生成并传入计划，并非从获授权的 pro 入口或生产实时 30m 数据源装配；CE 公共实盘部署仍拒绝。此证据证明会话消费已传入计划的行为，不证明端到端实盘接线或真实成交。仓外：`ac6001-live-mechanism-review.t8qJoc/oracle.json`、`tests.xml`。

- 任一 `AC-6001`～`AC-6013` 出现空测试、skip、xfail、仅测试 mock 自证、修改既有质量阈值或删除失败注入，均视为未通过。
- `AC-6001`、`AC-6004`、`AC-6005`、`AC-6013` 的一致性验证必须使用独立手算/固定 fixture oracle，不得调用被测函数本身生成期望值。
- `AC-6006`、`AC-6009` 必须使用真实数据库/文件系统临时目录与真实子进程/子会话，不能用纯内存布尔开关替代。
- `AC-6003`、`AC-6005` 不得破坏任何现有已发布的金标准测试断言结果。

## 3. 与旧审查编号的关系

- 本表每条 AC 完成后，对应的原始编号（N-x/R-x/D-x）应在 `DECISIONS.md` 中追加一行"已由 AC-60xx 收口"，避免同一事项被未来版本重复发现。
- 若某条 AC 在实现评审中被进一步推迟（例如 FR-6001 的设计评审认为风险过高），必须在本文件追加一条"deferred"状态记录并写明新的决定编号，不得静默消失。

## 4. Review 关注点

1. `AC-6001`/`AC-6002` 的设计评审是否需要先于实现单独进行（建议：是，参见 spec.md §4 批次 D）。
2. `AC-6006` 的"独立进程/会话"具体实现方式（新子进程 vs. 现有隔离机制复用）需要在 `interfaces.md` 中定稿后才能开工。
3. `AC-6007` 若调研结论是"BaoStock 确无可用信号"，验收标准是否允许仅以文案提示满足，还是必须退回给维护者重新确认 D-44 的既有决定。
