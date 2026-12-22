# docs 与代码全面审查

审查提交为 `8731a9c1`（`fix daily cheat-on-close paper execution`）。本次仅新增审查记录，没有修改产品代码或 `docs` 内容。

## 审查范围与证据

- 对照了 `docs/` 下的执行时序、仿真与 Shadow-Run、策略风洞、数据源、初始化、运维、故障排查和开发验收文档。
- 重点核对了 `quantide.service.backtest_options`、`paper_admission`、`strategy_session`、`strategy_tasks`、`provider_cli`、`provider_sync`、数据集 schema/readiness 以及安装迁移代码。
- `mkdocs build --strict` 通过。
- `ruff check quantide` 通过。
- `tests/unit/quantide/service/test_daily_close_admission.py`、`test_daily_close_window_session.py`、`tests/unit/quantide/data/datasets/test_provider_cli.py` 和 `test_provider_coverage.py` 共 69 个测试通过。
- `python -m scripts.artifact_paths --check-layout` 通过。
- 仓库全量 `ruff check tests` 仍有历史测试文件的 917 条既有风格/未使用导入诊断，本次没有修改这些测试文件。

## 必须修复的文档不一致

### P1：仿真入口仍写成只能使用 `next_open`

涉及：

- `docs/paper-trading.md:7`
- `docs/troubleshooting.md:24`
- `docs/developer-acceptance.md:139`
- `docs/quickstart.md:17`（措辞容易被理解为唯一模式）

当前实现已经允许日线 `cheat_on_close`。`resolve_paper_execution()` 解析日线收盘模式，`paper_execution_gap()` 对日线收盘模式放行，`StrategySession.tick()` 在收盘前窗口进入 `_daily_close_window_signal()`，并通过持久领取记录、提交前时钟复核和重启去重来保护委托。

建议统一改为：

> 回测必须显式声明与仿真一致的成交模式。日线可以使用 `next_open` 或 `cheat_on_close`。后者要求运行时有实时行情，并在收盘前 `n` 分钟提交。30 分钟只有内置 `LightGBM30mStrategy` 的受信收盘入口可用，其他 30 分钟策略使用 `next_open`。

`developer-acceptance.md` 还把本地风洞 `PASS` 写成所有策略的前置条件。当前门禁对官方内置策略且只使用内置因子采用发布认证直接放行，本地 `PASS` 只适用于用户策略或叠加外部自定义因子的情况。该段应与 `strategy-wind-tunnel.md` 和 `paper-trading.md` 统一。

### P1：`docs/data-providers.md` 的退出码矩阵自相矛盾

`docs/data-providers.md:110` 同时把含拒绝切片的 `PARTIAL` 写成退出码 `2`，又把切片异常的 `PARTIAL` 写成退出码 `4`。实现中也有两条结果路径：

- `quantide/service/provider_cli.py:320-351` 的 `SyncOutcome(status="partial"/"failed")` 返回 `EXIT_INSUFFICIENT`（4）。
- `quantide/service/provider_cli.py:368-383` 的 `_sync_success_response()` 只要 `plan.refused` 或 `plan.failed_slices` 非空就返回 `EXIT_CONTRACT`（2）。

因此同样的“部分失败”可能因进入的内部路径不同而得到不同退出码。建议先确定契约，再让两条路径使用同一映射。推荐保留以下语义：

- `2`：声明/所有权/不可写等契约拒绝，包括 `refused` 和 `NOT_WRITABLE`。
- `4`：上游失败、超时、取消、部分切片失败或证据不足，包括 `failed_slices`。
- `0`：所有请求切片成功。

同时补一个测试，分别覆盖 `refused + no failed_slices`、`failed_slices + written_slices`、`not_writable` 和全成功四种组合，并把文档改成表格，避免再由自然语言产生歧义。

### P1：`docs/operations.md` 同一节对迁移实现状态给出相反结论

`docs/operations.md:49` 明确写出安装器已接通 `check → 停旧服务 → 备份 → apply → 切换 current → 启动 → 健康检查`。同一文档 `docs/operations.md:57` 又写“迁移写入链、安装器编排和 Skill 分发仍未接入”。`docs/operations.md:67` 以及当前 `scripts/packaging/install.sh` 的实现表明，迁移链和安装器测试 registry 分支已经存在，生产 registry 目前只有 v1，覆盖既有 profile 的生产恢复/回滚仍有限制。

建议把状态拆成三句话：

1. Web 启动守卫、`doctor`、`migrate check`、`migrate apply` 和候选包 `backup`/`restore` 已实现。
2. 安装器编排已实现，并在测试 registry 下覆盖待迁移分支。
3. 生产 registry 仍为 v1，既有生产 profile 的就地恢复/回滚和官方 Skill 随安装包分发仍未提供。

### P2：初始化文档混淆“内置 Tushare 检查项”和“Provider 最小接入契约”

`docs/initialization.md:37` 把 ST、历史涨跌停、市值换手、指数日线和指数成分权重都写在第 5 步样本检查中，并称 ST 和历史涨跌停不能静默省略。代码中的 `REQUIRED_DATASETS` 是 `calendar`、`security_list`、`bars:1d`、`adj_factor`、`limit_price`，`bars:30m` 和 `st_status` 是可选数据集。`provider_coverage.py` 明确规定缺少 `st_status` 只告警，不阻断自定义 Provider 接入。

建议明确区分：向导对内置 Tushare 会额外探测研究/策略质量相关接口，Provider 最小接入只按 `REQUIRED_DATASETS` 判断；自定义 Provider 缺少 PIT ST 时允许接入，但必须在报告和回测门禁提示 ST 过滤能力缺失。这样既保留内置账号权限检查，也不会让用户误以为所有额外接口都是 Provider 的最小合同。

## 代码审查发现

### P1：Provider 同步失败映射需要统一

这是代码层面的可确认问题，和上面的文档矛盾相互印证。`_sync_failure_response()` 将 `status="partial"/"failed"` 统一映射为 4，但 `_sync_success_response()` 对 `failed_slices` 也映射为 2。建议把失败切片从契约拒绝中分离，统一映射为 4，并保留 `refused`/`not_writable` 的 2。修复后应补充四种组合测试，确保 CLI、Web 和 AI 工坊收到相同状态。

### P2：日线 `cheat_on_close` 的实时行情前置条件没有在同一处强制

`paper_admission.py:23-27` 的文档字符串写明运行时必须有实时行情，但 `paper_execution_gap()` 只解析成交计划，不检查实时行情新鲜度。实时行情健康由独立的 `DataReadinessMonitor.check_quotes()` 以 60 秒阈值写入风险事件，`StrategySession.tick()` 只直接检查复权因子，不直接读取这个健康状态。

这不一定会造成错误成交，因为策略自身可能因没有行情而没有信号，且风险中心会报告行情中断。但它允许一个没有实时行情的日线收盘模式运行时进入回调，容易把“已接纳”误解为“当前可以生成有效收盘信号”。建议二选一并在文档中写清：

- 在收盘回调前增加统一的 quote freshness gate，缺行情时记录可恢复风险事件并跳过策略回调；或
- 明确实时行情只是运行时条件，不是部署门禁，并在 UI/风险事件中心显示“已接纳但等待实时行情”的状态。

建议至少增加一个测试，验证无实时行情时不会调用日线 `cheat_on_close` 策略回调，也不会生成伪造候选。

### P2：现有测试覆盖了收盘窗口的边界，但缺少真实 PaperBroker 端到端证据

`test_daily_close_window_session.py` 使用轻量 Broker，覆盖了窗口内提交、跨收盘拒绝、收盘后不提交。它没有覆盖真实 `PaperBroker` 的复权因子门禁、实时行情读取、手续费/滑点和持久成交记录。建议补一个临时 profile 测试，从真实 PaperBroker 构造日线收盘运行，验证订单最终写入、`order_time` 在 14:57–14:59、缺行情不会下单、缺复权因子不会下单。

## 已确认一致的部分

- `docs/execution.md` 已正确描述日线 `cheat_on_close` 需要实时行情，决策时刻按交易日收盘时间减去 `n` 分钟，并支持提前收盘日历。
- `docs/strategy-wind-tunnel.md:125` 已正确描述日线两种成交模式、30 分钟受信例外和 1M 的下月开盘意图。
- `docs/paper-trading.md` 的 Shadow-Run 触发描述与 `StrategyTaskManager` 的同步完成消息、30 分钟闭合槽位回放实现一致。
- `docs/quote-extensions.md` 对实时行情方案自动安排观察、重启恢复、同步完成后比对和失败反馈的描述与 `quote_observation.py`/`ai_quote_tools.py` 一致。
- 数据目录与临时 fallback 的说明和当前 `quantide.config.paths`/初始化守卫一致，`~/.millionaire` 作为用户数据目录的说法没有发现代码冲突。

## 建议实施顺序

1. 先统一 Provider `failed_slices` 的退出码，并补矩阵测试。
2. 同步修正文档中的 `next_open` 唯一前置条件、风洞 PASS 前置条件和迁移状态描述。
3. 决定实时行情是部署门禁还是运行时门禁，并实现对应的统一状态与测试。
4. 最后补真实 PaperBroker 的日线收盘端到端测试，再更新验收文档。
