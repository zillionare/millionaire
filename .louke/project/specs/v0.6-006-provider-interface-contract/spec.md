# AI 数据源通用化、分数据集接口与复权换算收敛 — 方案草案（待 Review）

- **Spec ID**：`v0.6-006-provider-interface-contract`
- **状态**：`Draft for review`，尚未开工；等待外部 Agent 审查后再定稿实施。
- **日期**：2026-12-21
- **基线**：`release/rc03`，`9d66774e fix(wind-tunnel): scope required case coverage to request market`
- **范围**：历史行情数据源（AI 数据源工坊 + 自定义 Dataset Provider）的通用化契约、分数据集接口、数据能力核查、预检与复权换算。实时行情工坊的同类硬编码只在 §2 中列出审计结果，是否同批修改待 Review 决定。

## 1. 背景与已确认的问题

本轮在 `mini-two` 接入 AI 生成的 Tushare 历史 Provider 时，暴露了四个相互关联的问题。

### 1.1 AI 提示词写死了具体数据源的接入配方

当前 Provider 提示词和契约中包含面向 Tushare/BaoStock 的具体接入指令，例如：

- `quantide/service/ai_provider_context.py:82-84`：
  - “Tushare 历史接入：token 只从 TUSHARE_TOKEN 环境变量读取；日历用 trade_cal，股票列表用 stock_basic，日线用 daily，复权因子用 adj_factor，涨跌停用 stk_limit”
  - “ST 没有 PIT 依据时不要声明 st_status”
- `quantide/service/ai_workbench.py:122-123`：写死“用户已保存的 Tushare Token 会作为 TUSHARE_TOKEN 注入”
- `quantide/service/ai_workbench.py:190`：写死“不声明 BaoStock 不提供的 limit_price”
- `quantide/service/ai_workbench.py:144-179`：示例 Provider 用单一 `read(request)` 只实现 `st_status`，与新接口契约和“可选数据集仍要尽力实现”的方向不一致。

问题在于：**Millionaire 只应该规定“必须交付哪些标准数据集、每个数据集的数据格式和接口签名、质量/缺失语义与验证门禁”**。具体数据源用什么 HTTP 接口、哪些上游字段、如何分页/限流、如何映射到标准接口，必须由 AI Studio 中的模型根据用户提供的公开资料自行探索。若靠 Millionaire 内置的具体厂商映射才能通过验收，则测试环境表现良好、用户接入未出现过的数据源时就会失败。

### 1.2 数据集是“可选”，但被模型当成“可以跳过”

当前提示词对 ST 的表述是“没有 PIT ST 就不要声明”，且没有要求先核查数据源是否实际提供 ST、复权因子、涨跌停等能力。结果：

- Provider 只声明了 `calendar`、`security_list`、`bars:1d` 三项能力；
- 虽然 Tushare 有 `stock_st`、`st`、`namechange` 等历史 ST 能力，Provider 没有实现 `st_status`；
- 注册结果 `st_verified=false`，只能按警告处理、不存储 ST；
- 页面提示“未声明独立 st_status”只说出了“Provider 没声明”，并不代表“数据源没有 ST”。

需要区分两件事：

- **ST 不是接入阻断项**（没有可信 PIT ST 时允许接入，但必须警告且不存储）；
- **但任何可选数据集都不能因为“可选”就不核查、不实现**：只要数据源实际提供且能通过标准接口交付，Provider 就必须实现并声明。只有确认数据源不提供、无权限或无法构成 PIT 数据时，才允许不声明，并必须留下能力核查证据/原因。

### 1.3 接入预检复用 `bars:1d` 做复权换算，导致全市场重拉与限频

`mini-two` 本地已有 `2,406,140` 行日线、`5,636` 只证券（`2025-03-03 ~ 2026-12-18`）。当前预检链路：

- `quantide/service/provider_preview.py`：
  - `_bars_preview_plan()` → `_overlap_preview_plan()` → `_overlap_assets()` 取本地重叠窗口内全部 5,636 只资产；
  - `_collect_previews()` 读取核心数据集 `bars:1d`，同时把结果存入 `factor_frames`；
  - `_factor_preview_frame()` 再从 `bars:1d` 帧里取 `adjust` 做复权计划。
- Tushare 自定义 Provider 的 `_read_bars_1d()` 在 `request.assets` 非空时走 `_collect_by_codes()`，对每只证券依次请求 `daily`、`adj_factor`、`stk_limit`。
- 结果：预检对 5,636 只证券逐只请求 `daily`，无节流；默认 512 MB 子进程内存溢出（`945504256 > 536870912`），提高内存后又在约 68 秒触发 Tushare `daily` 300 次/分钟限频，复权因子全部缺失。

价格类数据已经通过风洞，复权换算阶段只需要复权因子，不应该请求 `bars:1d`、`daily` 或 `stk_limit`。同时，`provider_preview` 也不应该为了覆盖率检查把本地全量重叠资产完整重拉一次。

### 1.4 复权换算要求“全重叠窗口残差”，超出“拼接处连续”的需求

当前 `quantide/data/datasets/factor_switch.py` 的 `build_factor_plan()`：

- 要求新旧复权因子在**整个重叠窗口**每一天的比值都只差同一个常数；
- 取比值中位数和最大残差，残留超过 `1e-4` 就拒绝；
- 因此必须拉取每只资产重叠区间内的所有因子日期。

按用户明确要求，复权换算只需要保证**旧历史与新 Provider 数据的拼接处连续**：

- 对每只资产，取其自己的**最后一个有旧复权因子的重叠交易日** `t*`；
- `k_a = f_new(t*) / f_old(t*)`；
- 旧行 `adjust *= k_a`，其余字段不变；
- 不需要全区间比例恒定的阻塞校验，也就只需要每只资产在 `t*` 的因子值。

### 1.5 当前契约没有在 `schema.py` 中规定分数据集接口

当前：

- `quantide/data/datasets/schema.py` 只定义数据 schema、ID、主键、dtype；
- `quantide/data/datasets/ports.py` 定义 `DatasetRequest`、`DatasetCapability`、`ProviderPlugin` 和分数据集 Port，但 Provider 插件本身只导出**一个**通用 `read(request)` 分发函数；
- `bars:1d` schema 又把 `adjust`、`is_st`、`up_limit`、`down_limit` 混在日线列中，与独立的 `adj_factor`、`st_status`、`limit_price` 数据集重叠；
- 多个品种即使来自同一个上游接口，Provider 端也没有被强制实现为独立接口。

用户要求：

1. `schema.py` 不仅规定数据格式，也规定接口格式（抽象接口），Provider 必须具体实现；
2. Millionaire 在接入历史数据源时，应优先核查/要求 Provider 分别实现 `calendar`、证券列表、OHLCVA、复权因子、ST、涨跌停等品种接口，便于后续 Millionaire 自己按标准接口调用校验与同步，也避免 Provider 漏掉某种能力；
3. 即使数据源中某两个品种通过同一上游接口提供，Provider 端也必须通过两个接口分别实现。

## 2. Millionaire 内同类问题审计

已检索 AI 提示词、工具描述、技能文档及环境变量注入路径。结论：**历史 Provider 的提示词/技能存在多处具体数据源硬编码；实时行情工坊也有一套独立的厂商硬编码逻辑；凭证注入目前只识别 Tushare。** 建议按范围分级处理。

### 2.1 明确应在本规格内移除/泛化的历史 Provider 内容

| 位置 | 现状 | 处理方向 |
| --- | --- | --- |
| `quantide/service/ai_provider_context.py:82-84` | Tushare 接口/字段/环境变量映射；ST “无 PIT 依据不要声明” | 删除全部厂商 API 映射，换成通用数据集接口与能力核查规则 |
| `quantide/service/ai_provider_context.py:71-72` | ST 可选表述容易被理解为跳过 | 改为“可选仅在数据源不具备时豁免阻断；有能力必须实现并通过验证” |
| `quantide/service/ai_workbench.py:122-123` | 写死 TUSHARE_TOKEN 注入和 Tushare 用户提示 | 改为通用 `env_requirements` 凭据注入机制描述 |
| `quantide/service/ai_workbench.py:190` | “不声明 BaoStock 不提供的 limit_price” | 删除厂商名；改为通用“未实现/无权限/不提供的数据集不声明并给出证据” |
| `quantide/service/ai_workbench.py:144-179` | 单一 `read()` + 只实现 `st_status` 的 CSV 示例 | 按新分接口契约替换或简化；避免示例只声明可选数据集、与核心能力要求冲突 |
| `skills/millionaire-provider-authoring/SKILL.md` 及 `.github/skills/...` | 文档来源固定写 Tushare/AxData；命令/契约仍基于单 `read` 与旧数据格式（含 `price_status` 等旧列名）；提到腾讯演示 | 更新为通用能力探索、分数据集接口和当前 schema；移除对具体上游的固定指引（产品内置功能的说明可留在用户文档中） |

### 2.2 需要 Review 决定是否同批处理的类似问题

| 位置 | 现状 | 风险/建议 |
| --- | --- | --- |
| `quantide/service/ai_quote_tools.py:43`、`ai_quote_selection.py:77-108` | 实时行情工坊提示/选择逻辑含 `tushare`、`tencent`、`腾讯财经` 等特定源分支和提示 | 属于实时行情方案/内置权限检查，不是历史 Provider；但同样存在“提示词按具体源给规则”的问题。建议拆到独立规格，由运行时能力元数据替代固定厂商提示 |
| `quantide/service/ai_provider_context.py:62-66` | 历史/实时分流提示中直接提“腾讯 30 天演示、rt_k” | 可作为产品边界文案保留或泛化为“内置演示/实时扩展”；若坚持提示词完全厂商中立，应同步改写 |
| `quantide/config/settings.py:310-319`、Web 数据源设置页、`provider_env.py` | `provider_environment()` 只返回 `TUSHARE_TOKEN`；设置页只有 Tushare Token 输入 | 通用 Provider 的多数据源凭据需要通用保存/注入机制，否则“去掉 Tushare 特殊提示”后其它源仍无法保存 token。至少需明确是否纳入本规格 |
| `docs/ai-development.md`、`docs/initialization.md` 等 | 描述内置 Tushare/BaoStock 功能及向导规则 | 这是内置产品能力文档，不是 AI 接入配方，可保留；不要把内置说明复制进 AI 提示词 |

## 3. 目标方案

### 3.1 总原则

1. **Millionaire 只规定标准**：数据集清单、必选/可选策略、schema、接口签名、缺失语义、单位/时间/PIT 语义、风洞与注册门禁、性能/凭据安全原则。
2. **模型负责探索数据源**：AI Studio 在用户提供网址/资料后，自行阅读公开文档、识别上游接口与字段、拆分品种、设计分页/限流、生成 Provider 并修复风洞差异；提示词不提供任何具体厂商的接口或字段映射。
3. **一品种一接口**：每个标准数据集在 `schema.py` 有独立抽象接口；Provider 必须分别实现对应方法，即使内部共享上游请求/解析 helper。Millionaire 只通过对应接口请求该数据集，不依赖 Provider 的通用分发器。
4. **能提供就必须实现**：可选数据集不阻断接入，但必须优先核查；有权限且能构成标准数据的，必须实现并通过验证。只有确认不提供/无权限/无法构成 PIT 时才省略并给出原因。
5. **复权换算只保证拼接连续**：只调用复权因子接口，逐资产取最后重叠交易日，计算乘数，不做全区间比例恒定门禁。
6. **预检分离与有界**：覆盖率预检只做小样本/声明核查；复权预检只读必要因子；不得在全量本地资产上重拉行情。

### 3.2 标准数据集与 Provider 接口契约

建议将所有核心/辅助数据集统一放入 `quantide/data/datasets/schema.py` 定义，格式如下（实现时可按导入依赖调整模块拆分，但 `schema.py` 必须是 schema + interface 的单一事实来源）：

```python
@dataclass(frozen=True)
class DatasetRequest:
    dataset: DatasetId
    markets: tuple[str, ...] = ()
    assets: tuple[str, ...] = ()
    start: str | None = None
    end: str | None = None
    interval: str | None = None

class CalendarProviderInterface(Protocol):
    def read_calendar(self, request: DatasetRequest) -> pl.DataFrame: ...
```

每个数据集对应唯一方法，建议方法名与数据集一一对应：

| 数据集 | 抽象方法 | Provider 输出内容 | 连接要求 | 能力核查策略 |
| --- | --- | --- | --- | --- |
| `calendar` | `read_calendar` | 交易所日历，`exchange` 用 `SSE/SZSE/BSE` | 必需 | 必须实现并声明覆盖市场 |
| `security_list` | `read_security_list` | PIT 证券主数据（上市/退市/类型） | 必需 | 必须实现并声明覆盖市场 |
| `bars:1d` | `read_bars_1d` | **OHLCVA + 原始未复权价** | 必需 | 必须实现并声明覆盖市场；不含 `adjust/up_limit/down_limit/is_st` |
| `adj_factor` | `read_adj_factor` | 独立累计乘性复权因子 | 必需 | 必须实现并声明；不得用 `1.0` 填充未知 |
| `limit_price` | `read_limit_price` | 独立权威涨跌停价 | 必需 | 必须实现并声明；不得推算/伪造 |
| `st_status` | `read_st_status` | 独立 PIT 历史 ST 状态 | 可选（不阻断接入） | **必须优先核查；数据源有能力则必须实现并通过 664 行样本** |
| `bars:30m` | `read_bars_30m` | 30 分钟 OHLCVA | 可选 | 有能力则实现；缺失给 daily_only 警告 |
| `security_history` | `read_security_history` | 历史名称/代码继承等 | 可选 | 有能力则实现；缺失不阻断 |

关键约定：

- `schema.py` 中 `DatasetSchema` 增加/关联接口元数据（如方法名、必要/可选策略），并导出 `DATASET_INTERFACES` 或等价映射；Provider 作者只导入 `schema.py` / `ports.py` 白名单模块即可实现。
- `ProviderPlugin` 不再接受通用的 `read(request)` 作为新 Provider 契约；改为持有实现对象（实现全部声明接口）或显式按数据集注册实现。框架检查：
  - 声明的每个 capability 必须有对应接口方法；
  - 实现方法必须匹配其数据集接口签名；
  - 未声明但实现的方法如何处理需统一（建议记录并警告/拒绝，避免声明与实现漂移）；
  - 同一个上游 API 同时返回日线/复权/涨跌停时，Provider 仍分别实现 `read_bars_1d`、`read_adj_factor`、`read_limit_price`，内部可共享一个有节流的 fetch helper，但返回各自标准 schema。
- **日线 schema 拆分**：Provider 的 `bars:1d` 输出只包含 `date, asset, open, high, low, close, volume, amount` 等 OHLCVA 字段（基准 schema 以最终接口评审为准）；`adjust` 由 `adj_factor` 提供，`up_limit/down_limit` 由 `limit_price` 提供，`is_st` 由 `st_status` 提供。Millionaire 本地存储/读取层可以继续物化兼容的合并列（`data/bars/daily` 物理列和下游消费视图），但该物化是平台内部实现，不能再要求 Provider 在 `bars:1d` 中重复返回辅助列。
- 对旧 Provider 文件（单 `read(request)`、旧 schema）需要明确迁移策略：
  - 建议新 Provider API 版本直接要求分接口实现；旧文件在发现/检查时报 `legacy_provider_contract`/`UNVERIFIED`，提示重新生成，不静默回退通用分发器；
  - 或者保留只读兼容适配器并给明确弃用警告，但 AI Studio 绝不再生成旧格式。Review 时确认选择。

### 3.3 可选数据集的“必须核查、有能力就实现”规则

1. 在 AI Provider 提示词中加入**通用能力核查清单**，要求模型开始编码前按数据源资料确认：
   - `calendar`、`security_list`、`bars:1d`（OHLCVA）、`adj_factor`、`limit_price`；
   - `st_status`、`bars:30m`、`security_history`（可选但必须核查）；
   - 每个品种的支持市场、日期范围、权限/积分、字段、单位、PIT 语义、按日批量能力、限频。
2. 对每个数据集记录三态结论：`supported` / `unsupported` / `permission_or_evidence_missing`；只有后两者可省略声明，前者必须实现并进入风洞。
3. `st_status` 仍不阻断接入，但没有声明时页面提示不能只写“未声明”，应同时区分“Provider 未实现”与“数据源不提供/无权限”（可先沿用警告，把能力核查结果放进会话/Provider 诊断）。
4. 现有 ST 规则保持不变：
   - 只有独立 `st_status` 通过风洞验证才 `st_verified=true`；
   - 未验证不写入 ST（`is_st` 保持 NULL）；
   - `bars:1d.is_st` 永远不是验收证据。
5. 风洞/接入预检若声明 `st_status`，按独立数据集校验 664 行样本及 `st_on/st_off` case；若数据源只有 ST 名单接口，模型需自行补全非 ST 资产为 `false` 并处理 PIT 语义，不能只返回 ST 行。

### 3.4 AI 提示词、工具提示与 Skill 改写

1. 删除所有厂商 API、字段名、环境变量名、积分/限流阈值和特定源限制（Tushare/BaoStock/腾讯/AKShare 等）从：
   - `PROVIDER_PROMPT`
   - `provider_contract()`
   - 工具描述/错误提示中属于接入配方的部分
   - `skills/millionaire-provider-authoring/SKILL.md` 及 `.github` 镜像
2. 提示词只保留：
   - 业务边界（历史数据 vs 实时行情、哪些需要用户授权、不能绕过权限和限速）；
   - 标准数据集清单、接口必须分别实现、schema/单位/时间/缺失语义；
   - 能力核查要求（必须查全所有数据集，可选不等于跳过）；
   - 通用性能原则：**如果数据源支持按交易日/批量获取全市场或区间数据，优先按交易日批量请求，避免逐证券循环**；必须分页、节流、尊重供应商限频，失败可重试但不能绕过；
   - 通用凭据规则：Provider 用 `env_requirements` 只声明变量名，Millionaire 只在隔离环境注入用户已保存的对应值；缺失时报告 `missing_env`，不得在代码、日志、对话或提交中写密钥；
   - 工具与证据门禁：先读用户确认的资料 → 能力核查 → 实现分接口 → 风洞修复 → 注册；不能把文档阅读/格式通过当验证通过。
3. 用自动化测试/扫描防止回归：
   - 对 `PROVIDER_PROMPT`、`provider_contract()`、历史 Provider 相关 tool description 做断言，禁止出现具体厂商名及上游 API 字段名（注意标准数据集 ID `adj_factor` 等自身可保留）；
   - Skill 文件同样检查是否回到厂商固定指引。
4. 如需“查阅资料”能力，继续沿用用户确认过的公开 HTTPS URL 工具；模型自行从资料中找到接口，不内置厂商文档接口映射。是否新增更通用的文档检索在本规格中不做强制要求，现有 URL 读取能力先满足流程。

### 3.5 接入预检：覆盖率检查与复权换解决耦

1. **覆盖率预检**
   - 不再通过一次全量 `bars:1d` 请求同时做覆盖和因子检查。
   - 对每个声明接口分别做有界的小样本预览（使用样本集的少量资产/短日期范围，或复用最近风洞 PASS 证据 + 少量接口存在性检查）；禁止把 `old_daily` 的全部资产传给 `bars:1d`。
   - 检查项按新数据集映射：
     - `calendar`、`security_list`、`bars:1d`、`adj_factor`、`limit_price` 为必需；
     - `bars:30m` 缺失 → daily_only 警告；
     - `st_status` 缺失/未声明 → ST 警告；
     - 日线必需字段仅校验 OHLCVA（不再把 `adjust/up_limit/down_limit` 塞进 `bars:1d` 必需字段）。
   - 预览异常写入结构化诊断并记录到服务日志（仅记录 provider_id/dataset/市场/请求范围和错误摘要，不记录 token/URL 查询串等敏感内容），避免当前“页面可见、服务日志不可见”。

2. **复权换算预检与执行**
   - 只调用 Provider 的 `read_adj_factor`（或者框架统一的 `read_adjust_factor` 端口），完全不请求 `bars:1d`/`daily`/`stk_limit`。
   - 算法：
     1. 读取本地旧日线的 `(asset, date, adjust)`；对每个 `adjust` 非空的资产，求其最后一个日期 `t_a = max(date)`。
     2. 按 `t_a` 分组构建 `DatasetRequest(dataset="adj_factor", markets=..., assets=该日期资产, start=t_a, end=t_a)`。
        - 对单日全市场接口，Provider 可内部按 `trade_date` 一次取全市场（分页过滤请求资产）；不同资产的“最后一个重叠日”若有多个，也只按这些日期分别请求，不拉整个历史区间。
        - 请求必须只包含旧数据最后一个重叠日，不传全量窗口。
     3. 校验新因子存在且为正有限值；`k_a = f_new(t_a) / f_old(t_a)`。
     4. 用 `k_a` 改写旧行 `adjust *= k_a`；保持备份与回滚；非正/缺失因子必须明确失败，不得用默认值替代。
     5. 删除/停用 `factor_switch.py` 中基于全重叠窗口的 median/max_residual 阻塞门禁（可保留非阻塞日志或 debug 统计，但不再为此请求全窗口数据）；保留旧值正数校验、资产级失败诊断和事务回滚。
   - 复权换算预检结果只需要包含每个资产的 `t_a`、`f_old`、`f_new`、`k_a` 及缺失/异常列表；不再包含全区间残差字段（或标记废弃）。
   - 需要明确 `preview` 的请求预算、超时和内存；分组日期多时由 Provider 自行批量化/节流，不能退回逐资产全量请求。

3. **与同步/存储的衔接**
   - 预检只读，不写盘；通过后 `provider_switch` 仍按既有事务顺序改写旧 `adjust` → 启用切片 → 创建仅追加新数据的同步任务，失败继续回滚。
   - 由于 Provider 端已拆成独立 `bars:1d` 与 `adj_factor`，接入时启用/同步必须同时覆盖所有必需接口切片；本地存储读取视图继续能提供下游需要的合并列（`adjust`/`up_limit`/`down_limit`/`is_st`），但由平台按独立接口数据合并或写入兼容物化表；需专门验证不影响现有回测/研究读取契约。
   - 新 Provider 同步新日期时只追加新数据，不覆盖旧历史；复权换算只改写旧行的 `adjust` 列。

## 4. 主要文件与模块影响面

- `quantide/data/datasets/schema.py`：数据集/接口协议、请求类型（若迁移）、必选/可选用途、`bars:1d` 与辅助数据集拆分、接口元数据。
- `quantide/data/datasets/ports.py`：`ProviderPlugin` 改分接口实现或兼容层；`ProviderDatasetPorts` 按接口调用；补充接口缺失诊断。
- `quantide/data/datasets/discovery.py`、`provider_service.py`、`provider_runner.py`、`provider_preview.py`、`provider_sync.py`：
  - 能力声明与接口一致性检查；
  - 预检拆分、因子接口调用、请求范围有界化；
  - 覆盖率门禁字段调整（`provider_coverage.py`）、错误诊断/日志；
  - 同步/存储合并兼容。
- `quantide/data/datasets/factor_switch.py`：最新重叠日乘法计划；移除全区间残差门禁；更新数据结构/测试。
- `quantide/data/datasets/wind_tunnel.py`、`samples.py`、`scope.py`、`provider_coverage.py`、内置 Provider `builtin.py`/`builtin_fetch.py`：按接口逐数据集调用；OHLCVA 与独立因子/限价/ST 样本比对；更新内置 Tushare/BaoStock 适配入口为分方法实现；移除 `bars:1d` 对辅助列的依赖（或仅在内部存储物化层保留）。
- `quantide/service/ai_provider_context.py`、`ai_workbench.py`、`ai_provider_tools.py`：提示词/契约/工具描述去厂商化；新接口模板；能力核查与通用性能/凭据规则。
- `skills/millionaire-provider-authoring/SKILL.md` 与 `.github/skills/millionaire-provider-authoring/SKILL.md`：同步更新（保持字节一致）。
- 相关文档：`docs/data-providers.md`、`docs/data-wind-tunnel.md`、`docs/ai-development.md`、`docs/initialization.md`、`docs/SQEP.md`（更新当前实现与接口说明，区分内置能力与 AI 通用规则）。
- 测试：`tests/unit/quantide/data/datasets/`、`tests/unit/quantide/service/`、Provider CLI/Web/preview/wind tunnel 相关测试；样本/校验器版本与指纹需要随契约变更升级。

## 5. 验收与测试要点

1. **接口契约**
   - `schema.py` 定义每个数据集的抽象接口与方法；Provider 声明 capability 但没实现对应方法时，写入/加载/风洞/注册均明确失败。
   - 两个数据集来自同一上游接口时，Provider 分别实现两个接口方法仍能通过；若合并成单一输出或只实现其中一个，被门禁识别。
   - 旧单 `read()` Provider 的迁移路径和明确诊断有测试覆盖（不允许静默当成新契约通过）。

2. **能力与 ST**
   - 提示词/技能中不再出现 Tushare/BaoStock 等具体接入字段/API 配方（回归断言）。
   - 可选数据集缺失时：`st_status` 仍允许接入但警告且不写 ST；`bars:30m` daily_only 警告；`adj_factor`/`limit_price` 缺失阻止接入。
   - 若数据源支持 ST，Provider 必须能声明并通过独立 `st_status` 校验；`bars:1d.is_st` 不成为 oracle/存储源。

3. **预检与限频/内存回归**
   - 构造本地 5,636 只资产数据与“只计数请求并校验请求参数”的模拟 Provider：
     - 覆盖率预检不得传入全部旧资产做 `bars:1d` 全量读取；
     - 复权预检/换算阶段只收到 `adj_factor` 请求，绝不收到 `bars:1d`/`daily`/`stk_limit` 请求；
     - 每只资产只请求其最后重叠日所属日期分组，不请求完整重叠区间；
     - 内存不超预算，分组请求可在时间/限频预算内完成。
   - 模拟 HTTP/Provider 限频与异常：错误应结构化上报且服务日志可追踪（无密钥泄露），不把 “INCONCLUSIVE/限频” 伪装成 PASS 或覆盖旧数据。

4. **复权数学与事务**
   - 单资产/多资产/不同最后重叠日/停牌退市/缺失因子/非正因子/回滚等测试；
   - 验证 `k = f_new(t_last)/f_old(t_last)` 仅改旧 `adjust`，拼接日新旧因子连续，不要求全区间比例恒定；
   - 接入切换失败时旧因子/注册表/启用表回滚。

5. **端到端 AI Studio 验收**
   - 用全新会话，只提供用户确认的公开资料 URL，不注入任何厂商 API 提示，要求 AI：
     - 自行发现并实现 `calendar`、`security_list`、`bars:1d`、`adj_factor`、`limit_price`，以及该源实际支持的可选数据集（包括 ST）；
     - 通过风洞（包括独立 ST 样本，若源支持）并完成注册；
     - 接入预检只查复权因子接口，不触发 `daily` 全市场重拉/限频；
     - 同步/读取后本地下游功能保持可用。
   - 至少用两个不同数据源验证通用性（包含 Tushare 以及一个提示词从未提及的数据源），防止重新退化为厂商提示词依赖。

## 6. 待 Review 决策点

1. `bars:1d` Provider 输出是否按本草案彻底拆为纯 OHLCVA（推荐），还是保留 `adjust/up_limit/down_limit/is_st` 兼容列但仍要求独立接口（会产生重复/歧义）。
2. 旧单 `read(request)` Provider 文件是直接判定旧契约/需重生，还是保留版本化兼容适配器。
3. 通用 Provider 凭据存储/UI 是否纳入本规格（现仅支持 `TUSHARE_TOKEN`）；若不纳入，需确定其它源凭据注入方式。
4. `skills/` 文档和实时行情工坊的厂商硬编码是否同批清理，还是拆分单独规格。
5. `security_history`、`bars:30m` 的“可选但必须核查”要求细节及对应警告/诊断级别。
6. `st_status` 缺失是否只保留现有警告，还是要求 AI 在能力核查结论中显式区分“源无能力/无权限/未实现”。

## 7. 本轮不做

- 不在本轮修改任何代码、Provider、配置或部署。
- 不重新触发 `mini-two` 的 AI Studio 接入；等待 Review 结论后再按实施计划动手。
