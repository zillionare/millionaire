# 全量文档与因子风洞代码审查

审查对象是当前工作区代码与 `docs/` 全部 Markdown 文档。此前的 `docs-code-review.md` 主要围绕最近的成交模型、Provider 和初始化修改，覆盖范围并不等于全量文档审查。本报告重新逐文件核对了当前 `docs/` 目录的 37 个 Markdown 文件，并重点复核因子风洞及其测试。

本轮只新增审查记录，没有修改产品代码或文档。

## 一、因子风洞的实际防未来数据机制

### 1. 外部因子

`quantide/audit/plugin_factor.py` 注册以下检查：

- `plugin.contract` 检查输入列、日期类型、排序、主键唯一、输出行数和主键对齐、有限数值以及预热期空值。
- `plugin.cross_section_isolation` 将全市场计算结果与目标证券单独计算结果比较，捕获缺少 `.over("asset")` 的串证券污染。
- `plugin.deterministic` 连续执行两次并比较规范化摘要。
- `plugin.golden_cases` 在插件显式提供黄金样本时逐行对拍。
- `plugin.future_invariance` 在样本内部选取截断点，改变截断点之后的数值行情，再比较截断点之前的输出。

未来扰动的具体实现位于 `quantide/audit/future.py`：

1. 用 `available_at > cutoff` 找出未来行。
2. 对未来行的数值列使用 `zero`、`extreme`、固定种子的 `random` 三种模式修改。
3. 基线和扰动结果都截取到 `<= cutoff`，用规范化 IPC 摘要比较。
4. 有源码路径的插件分别执行 cold 分支和 warm 分支。warm 分支先在同一工作进程中计算完整基线，再计算扰动输入，以捕获模块级缓存保留未来统计量的情况。
5. 没有未来行、没有实际改变的单元格或没有有效的截断点前输出时，结果是 `INCONCLUSIVE`，不会伪造 `PASS`。

### 2. 内置因子

内置因子使用 `quantide/audit/factor.py`，检查 schema、metadata、deterministic 和 future invariance。Web/CLI 公共风洞入口 `quantide/service/factor_wind_tunnel.py` 默认传入 3 个内部截断点。

### 3. 测试是否真的包含未来数据负例

是。测试不是只检查正常因子能通过，确实包含会读取未来数据的因子和会隐藏未来统计量的状态缓存：

- `tests/unit/quantide/audit/test_plugin_audit.py::test_future_shift_fails_future_invariance` 使用 `shift(-1)`，断言 `plugin.future_invariance` 为 `FAIL`，并检查 `first_difference.kind == "future_dependency"`。
- `tests/unit/quantide/audit/test_plugin_audit.py::test_stateful_global_cache_cannot_hide_future_dependency` 使用模块级全样本缓存，断言 warm 分支同样失败。
- `tests/unit/quantide/audit/test_future_perturbation.py::test_future_perturbation_fails_full_sample_leak` 验证全样本泄漏被未来扰动捕获。
- `tests/unit/quantide/service/test_factor_audit_badge.py::test_failed_audit_keeps_fail_badge_and_first_difference` 验证失败结果会保留 FAIL 徽章和首次差异，并阻止因子进入选择流程。
- 同一测试文件还覆盖缺少 `.over("asset")` 的跨证券污染和没有源码路径时不能声称 cold/warm 证据。

本轮使用项目 `.venv` 执行了以下测试：

```text
85 passed, 6 warnings
```

专门的未来泄漏负例子集为：

```text
4 passed
```

因此，可以确认常见的负向 shift、全样本统计量缓存、跨证券串行污染和完整性不足都会被现有测试覆盖并拒绝。

## 二、因子风洞的关键代码问题

### P1：未来扰动只改变数值列，合法插件可以借助未来元数据或行结构绕过检查

证据：

- `quantide/audit/future.py:237-268` 只修改数值列，并明确跳过 `available_at`。
- `quantide/audit/future.py:392-397` 的 `_numeric_columns` 只返回数值列。
- `quantide/factors/plugins.py:297-334` 允许插件把 `available_at` 放进 `required_columns`，并将它送入插件 worker。
- 未来扰动仍把全部未来行保留在输入面板中。因此未来的 `date`、`available_at`、字符串或分类字段、行数和排序仍然保持不变。

我额外构造了一个插件，声明 `required_columns=("available_at",)`，把每只证券全窗口的最大 `available_at` 转成因子值。这个因子依赖未来元数据，但现有风洞给出：

```text
plugin.contract PASS
plugin.cross_section_isolation PASS
plugin.deterministic PASS
plugin.future_invariance PASS
overall PASS
```

这不是理论上的可能性，而是当前实现可以复现的放行路径。它意味着“未来扰动 PASS”目前只能证明对已扰动的数值行情具有不变性，不能证明因子没有读取未来元数据、未来分类值、未来行的存在性或全窗口日期统计量。

建议的修复方向：

1. 将 `available_at` 以及其它审计控制字段从插件可读输入中排除，或者明确禁止把它们声明为 `required_columns`。
2. 在每个截断点增加“删除未来行后重算”的 prefix-truncation 检查。这样可以捕获未来日期、行数、分类字段和存在性依赖。
3. 对允许的非数值扩展列增加未来行掩码或确定性替换，而不是只改 OHLCV 数值。
4. 增加回归测试，至少覆盖 `max(available_at)`、`max(date)`、未来分类字段聚合和未来行计数。

在这项修复完成前，因子风洞应被表述为“能捕获已覆盖的未来行情泄漏模式”，不能表述为对任意未来数据读取的完整证明。

### P2：文档对“所有检查都在独立子进程中运行”的表述过宽

`docs/wind-tunnel.md:29,52-55` 把外部插件的发现、烟雾预检和风洞计算统一描述为通过 `spawn` 独立子进程执行。

实际情况是：

- AI 工坊整体的风洞任务确实由 `quantide/service/ai_factor_tools.py` 的 `_wind_tunnel_worker` 放入独立进程。
- 插件发现和 future invariance 的 cold/warm 源码路径会调用受控 worker。
- 但 `plugin.contract`、`plugin.cross_section_isolation`、`plugin.deterministic` 等检查在风洞 worker 中直接调用 `compute_plugin`。CLI 的 `check_factor()` 也直接调用共享风洞服务，并不是每一个检查都再次创建插件子进程。

建议将文档改为：Web/AI 工坊的完整任务与外部插件发现运行在受控进程中，future invariance 的源码路径使用独立 cold/warm worker；其它检查在风洞 worker 内执行。这样不会把进程隔离范围描述得比实现更强。

### P2：默认截断点数量在低层 API 与公开文档之间不一致

- `docs/wind-tunnel.md:36,67` 把少于 3 个截断点描述为证据不足。
- `quantide/service/factor_wind_tunnel.py:197-198` 的公共服务默认使用 3 个截断点。
- `quantide/audit/factor.py:176-194` 的底层 `audit_factor()` 默认只生成 2 个内部截断点，现有测试 `test_default_audit_uses_multiple_interior_cutoffs` 也只要求 `>= 2`。

建议统一为 3 个，或者在低层审计命令的文档中明确写出“底层内置因子 API 默认 2 个，Web/CLI 风洞默认 3 个”。当前文档和测试会让读者误以为所有入口都执行同一数量的截断点。

## 三、全量文档核对发现

### P1：多个文档仍把 `next_open` 写成仿真的唯一成交前置条件

涉及：

- `docs/paper-trading.md:7`
- `docs/quickstart.md:17`
- `docs/troubleshooting.md:24`
- `docs/developer-acceptance.md:139`

当前代码已经支持日线 `cheat_on_close`。`docs/execution.md` 和 `docs/strategy-wind-tunnel.md:125` 已经写对，但上述入口文档会让用户误以为日线只能用 `next_open`。其中 `developer-acceptance.md:139` 还把本地策略风洞 PASS 写成所有策略都必须具备，和官方内置策略发布认证直接放行的实现不一致。

建议所有入口统一使用：

> 回测必须显式声明与仿真一致的成交模式。日线可以使用 `next_open` 或 `cheat_on_close`。日线 `cheat_on_close` 要求实时行情，并在收盘前 `n` 分钟提交。30 分钟只有内置 `LightGBM30mStrategy` 的受信收盘入口可用，其它 30 分钟策略使用 `next_open`。官方内置且只使用内置因子的策略按发布认证放行，用户策略或叠加外部因子才需要结构身份匹配的策略风洞 PASS。

`docs/backtesting.md:73` 的“`next_open` 等”也建议直接列出两个日线模式，避免读者自行猜测。

### P1：Provider `sync` 退出码文档与代码路径仍然不统一

`docs/data-providers.md:110` 同时把含拒绝切片的 `PARTIAL` 写为退出码 `2`，又把切片异常的 `PARTIAL` 写为退出码 `4`。

代码也存在相同分叉：

- `quantide/service/provider_cli.py:320-351` 的 `_sync_failure_response()` 对 `partial`/`failed` 返回 `EXIT_INSUFFICIENT`，即 4。
- `quantide/service/provider_cli.py:368-387` 的 `_sync_success_response()` 只要 `plan.refused` 或 `plan.failed_slices` 非空，就返回 `EXIT_CONTRACT`，即 2。

建议统一为：

- `2` 只表示参数、声明、所有权或不可写等契约拒绝。
- `4` 表示上游失败、超时、取消、部分切片失败或证据不足。
- `0` 表示所有请求切片成功。

并增加 `refused + no failed_slices`、`failed_slices + written_slices`、`not_writable` 和全成功四个矩阵测试。

### P1：`docs/operations.md` 对迁移链状态有相反描述

`docs/operations.md:49` 说迁移写入链和 `install.sh` 编排已经接通，`docs/operations.md:57` 又说迁移写入链、安装器编排和 Skill 分发仍未接入。

代码和同一文档的其它段落表明更准确的状态是：

- Web 启动守卫、`doctor`、`migrate check`、`migrate apply`、候选包备份/恢复和安装器编排已经存在。
- 生产 registry 目前仍是 v1，生产环境不会触发待迁移分支。
- 覆盖既有生产 profile 的恢复/回滚以及官方 Skill 随安装包分发仍未提供。
- CLI `millionaire skill install` 可以导出 Skill，但这不等于官方 Skill 已随安装包自动分发。

建议拆成“已实现的本地/测试链路”和“仍未提供的生产能力”，避免同页自相矛盾。

### P2：初始化文档混淆内置 Tushare 探测项与 Provider 最小合同

`docs/initialization.md:37` 把 ST、历史涨跌停、市值换手、指数日线和指数成分权重都写在第 5 步样本检查中，并使用了接近必需项的语气。当前 Provider 最小合同的必需数据集是 `calendar`、`security_list`、`bars:1d`、`adj_factor`、`limit_price`。`bars:30m` 和 `st_status` 是可选数据集，缺少 `st_status` 对自定义 Provider 只告警，不阻断接入。内置 Tushare 的额外探测可以保留，但应明确它是内置账号能力检查，不是所有自定义 Provider 的最小准入合同。

### P2：日线 `cheat_on_close` 的实时行情前置条件没有统一成一个执行门

此前报告已经指出：`paper_admission.py` 的说明写有实时行情要求，但 `paper_execution_gap()` 主要解析成交计划，实时行情健康由 `DataReadinessMonitor.check_quotes()` 独立写入风险事件，`StrategySession.tick()` 并不在同一处直接读取 quote freshness gate。

这不一定立即导致错误成交，但会出现“已经接纳”与“当前具备生成收盘信号的行情条件”之间的状态差异。建议要么在收盘回调前增加统一 quote freshness gate，要么明确把它定义为运行时条件，并在 UI/风险事件中心显示“已接纳但等待实时行情”。

### P2：日线收盘模式缺少真实 PaperBroker 端到端测试证据

当前收盘窗口测试覆盖了轻量 Broker 的窗口、跨收盘和重复触发边界，但没有一条真实 PaperBroker 端到端测试同时验证复权因子门禁、行情新鲜度、费用/滑点和持久成交记录。建议补充一个隔离临时 profile 的测试，覆盖有行情可下单、无行情不下单、缺复权因子不下单和订单最终持久化四个结果。

## 四、逐文件核对清单

以下 37 个文件已逐一检查。表中“已核对”表示没有发现除上文列出的事项之外的新的、可确认的代码不一致。

| 文件 | 结论 |
| --- | --- |
| `docs/SQEP.md` | 已核对。数据集、复权、缺失语义与当前 schema/provider 设计一致 |
| `docs/ai-development.md` | 已核对。AI 因子、Provider、实时源和策略工具入口与当前路由及工具白名单一致 |
| `docs/backtesting.md` | 已核对。发现 `next_open 等` 的措辞需要补充日线 `cheat_on_close` |
| `docs/broker-adapters.md` | 已核对。与 CE 仅模拟柜台、扩展边界一致 |
| `docs/builtin-strategy-regression.md` | 已核对。与内置策略回归入口一致 |
| `docs/data-providers.md` | 已核对。发现 `PARTIAL` 退出码矛盾 |
| `docs/data-wind-tunnel.md` | 已核对。L1/L2/L3、可选数据集和隔离说明与当前 Provider 代码一致 |
| `docs/design/data_service.md` | 已核对。与数据服务接口和持久化模型一致 |
| `docs/design/edition_features.md` | 已核对。CE/pro 边界与当前 feature gate 一致 |
| `docs/design/lightgbm_1d.md` | 已核对。与日线策略实现和模型训练口径一致 |
| `docs/design/lightgbm_30m.md` | 已核对。与 30 分钟闭合槽位和训练时点约定一致 |
| `docs/design/risk_program_selection.md` | 已核对。与风险程序选择接口一致 |
| `docs/developer-acceptance.md` | 已核对。发现 `next_open` 唯一前置条件和本地 PASS 绝对前置条件过时 |
| `docs/execution.md` | 已核对。日线两种成交模式和收盘前实时行情条件表述正确 |
| `docs/factor-analysis.md` | 已核对。研究输出与风洞门禁描述一致 |
| `docs/factors-and-ml.md` | 已核对。因子、标签、PIT 和自定义插件边界与实现一致 |
| `docs/index.md` | 已核对。导航链接和当前文档入口一致 |
| `docs/initialization.md` | 已核对。发现内置探测项与 Provider 最小合同混用 |
| `docs/installation.md` | 已核对。包名、监听、初始化安全默认值和 CE 依赖边界一致 |
| `docs/monthly-strategy.md` | 已核对。月线意图和下月开盘执行口径一致 |
| `docs/multi-interval-strategies.md` | 已核对。周期、预热和多周期边界一致 |
| `docs/native-installation.md` | 已核对。原生安装器、菜单栏/托盘和服务生命周期一致 |
| `docs/operations.md` | 已核对。发现迁移/Skill 状态的相反描述 |
| `docs/optimization.md` | 已核对。优化预算、样本外和结果持久化口径一致 |
| `docs/paper-trading.md` | 已核对。发现把 `next_open` 写成唯一模式，Shadow-Run 消息触发部分一致 |
| `docs/prediction-explanation.md` | 已核对。SHAP 和收益归因边界一致 |
| `docs/project-layout.md` | 已核对。开发产物目录与当前 artifact 规则一致 |
| `docs/quality.md` | 已核对。质量工具版本和布局门禁一致 |
| `docs/quickstart.md` | 已核对。发现转仿真步骤遗漏日线 `cheat_on_close` |
| `docs/quote-extensions.md` | 已核对。实时源观察、重启恢复和同步完成消息闭环一致 |
| `docs/risk-extensions.md` | 已核对。CE 风险扩展边界和示例适配器一致 |
| `docs/roadmap.md` | 已核对。后续方向没有被当前代码宣称为已交付 |
| `docs/scope.md` | 已核对。社区版边界和非承诺项一致 |
| `docs/simulated-counter.md` | 已核对。独立 HTTP 模拟柜台及其证据边界一致 |
| `docs/strategies.md` | 已核对。策略目录、扫描和用户代码边界一致 |
| `docs/strategy-audit.md` | 已核对。审计是证据工具而非任意 Python 的安全沙箱，表述准确 |
| `docs/strategy-wind-tunnel.md` | 已核对。策略风洞与当前门禁、日线两种成交模式一致 |
| `docs/troubleshooting.md` | 已核对。发现仿真诊断仍把 `next_open` 写成唯一模式 |
| `docs/ui.md` | 已核对。入口和 UI 按钮样式约定一致 |
| `docs/wind-tunnel.md` | 已核对。发现未来字段绕过边界、子进程表述过宽和低层截断点数量差异 |

## 五、验证命令与限制

已执行：

```text
项目 .venv 的因子审计相关测试：85 passed, 6 warnings
未来泄漏专门负例：4 passed
mkdocs build --strict：通过
.venv/bin/ruff check quantide：通过
python -m scripts.artifact_paths --check-layout：通过
```

限制和判断边界：

- 本报告没有修改代码，也没有把构造的 `available_at` 绕过示例加入正式测试套件。
- 负例测试证明了已覆盖的泄漏类别会被拦截，不能据此证明所有可能的未来依赖都已被穷尽。
- `ruff` 本轮只检查 `quantide`，没有把测试目录的历史风格诊断重新当作本次产品代码结论。
- MkDocs 严格构建通过只说明链接和文档语法可构建，不代表每一条业务叙述自动正确。

## 六、结论和优先级

1. 因子风洞已经具备真实的未来泄漏检测能力，测试中确实有带未来数据的因子，并且会被测试拒绝。
2. 当前机制还不是对任意未来读取的完整证明。`available_at`、日期、分类字段和未来行结构可以形成未被扰动的泄漏通道，这是本轮最重要的代码问题，应按 P1 处理。
3. 先修复未来行删除/元数据扰动门禁并加入回归测试，再统一 Provider 退出码和成交模式文档。之后再决定是否把低层内置因子默认截断点统一为 3 个。
4. 此前文档 review 确实偏重最近修改。本轮已对 `docs/` 37 个文件逐一核对，当前仍有多处文档和 Provider 状态映射问题未修复。
