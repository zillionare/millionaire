# AI 数据源通用化、分数据集接口、凭据管理与复权换算收敛 — 定稿规格

- **Spec ID**：`v0.6-006-provider-interface-contract`
- **状态**：`Approved / Final`（已完成外部 Review 并经产品负责人确认定稿）
- **日期**：2026-12-21
- **基线**：`release/rc03`，`24dfa5c6`
- **范围**：
  1. 历史行情数据源（AI 数据源工坊 + 自定义 Dataset Provider）的通用化契约、分数据集 7 接口协议、全量准入/可选返空策略、风洞复权连续性校验、预检与复权换算解耦、平台层写时原子合表物化；
  2. 通用自定义数据源凭据（Secret）配置 UI 与 AI 会话跳转闭环；
  3. 历史数据源与实时行情工坊提示词、`skills/` 文档同步去厂商化，并补充“开源参考实现仓库可借鉴接入”指引。

---

## 1. 背景与已确认的问题

在 `mini-two` 真实接入外部数据源及实时行情源的过程中，暴露出以下相互关联的问题：

### 1.1 AI 提示词写死了具体数据源配方，且误拒“参考实现型”开源仓库
- 历史 Provider 提示词和契约中残留面向 Tushare/BaoStock 的具体接口、字段名与环境变量硬编码（`ai_provider_context.py`、`ai_workbench.py`、`skills/millionaire-provider-authoring/SKILL.md`）。
- 实时行情工坊曾发生因为用户提供的开源项目（如 AxData）本身不直接提供在线数据端点、只提供获取上游行情的封装实现，而导致模型以“不是可直接接入的实时行情接口端点”为由拒绝接入。
- **原则**：Millionaire 只规定标准数据集清单、接口签名、schema、质量/缺失语义与验证门禁；具体上游接口探索完全交给 AI Studio 模型。用户给出的 URL 既可能是官方 API 文档，也可能是封装了上游请求的开源参考实现——若是后者，模型必须阅读源码/协议并借鉴其底层实现完成接入，不得拒接。

### 1.2 数据集能力策略不清（必选/可选边界与“可选被跳过”）
- 必须明确当前阶段的产品策略：**要么完全接入最小核心数据集，要么拒绝接入**（当前不做跨源拼接核心数据集；未来版本再开放多源拼接）。
- 同时区分“不阻断接入的可选能力”与“可以不查不写”：只要数据源实际能提供可选数据，就必须实现并返回真实数据通过风洞；只有确认数据源不提供或无权限时，才允许返回标准空表并注明原因。

### 1.3 接入预检复用 `bars:1d` 做复权换算导致全市场重拉与限频
- `mini-two` 本地已有 240 万+ 行日线、5,636 只证券。旧预检把全部 5,636 只资产传给 `bars:1d`，导致逐只拉取日线+复权+涨跌停、触发子进程 512 MB 内存溢出与上游限频。
- 覆盖率预检与复权换算必须解耦，复权换算阶段只能调用独立复权因子接口，绝不重拉日线或涨跌停。

### 1.4 复权换算过度要求全量全窗口重拉，且缺少样本期乘性连续校验
- 旧 `factor_switch.py` 在 5,636 只股票的全重叠窗口上做全区间残差校验，网络代价不可接受，且会被历史已退市股阻断。
- 正确分层：
  - **风洞阶段（仅 13 只样本股，零额外网络压力）**：对 `adj_factor` 增加全样本期乘性比值恒定校验（`max |r(t)/k - 1| <= 1e-4`），拦住单次事件因子/未累乘因子/倒数因子等错误实现；
  - **全市场切换预检与换算**：跳过本地最新交易日之前已退市、未来不再产生新数据的股票；仅对需继续拼接的在市资产取其最后重叠交易日 `t_a`，只请求 `read_adj_factor` 计算 `k_a = f_new(t_a) / f_old(t_a)`，保证拼接处连续。

### 1.5 当前契约未在 `schema.py` 规定分数据集接口，且混合宽表与旧单 `read()` 存在歧义
- Provider 插件只导出单一 `read(request)`，且 `bars:1d` 与 `adj_factor`/`limit_price`/`st_status` 混用列，导致接口职责重叠、同步易写入不一致列集。
- **不考虑旧 Provider 文件迁移**：Millionaire 尚未发布；即使未来用户在 AI Studio 生成的 Provider 文件也属于用户自有产物，Millionaire 不维护旧单 `read(request)` 兼容层或迁移逻辑，直接执行干净的新分接口契约。

### 1.6 通用自定义数据源缺少凭据（Secret）配置入口
- 当前 `provider_env.py` 与设置页只支持 `TUSHARE_TOKEN`，无法为任意需要 Token 或用户名/密码的自定义数据源保存和注入凭据。

---

## 2. 清理与泛化范围（全部纳入本规格）

| 位置 | 现状 | 本规格处理 |
| --- | --- | --- |
| `quantide/service/ai_provider_context.py` | 含 Tushare 字段/API 配方、模糊的 ST 可选表述 | 删除全部厂商配方，改写为通用 7 接口契约与能力核查规则 |
| `quantide/service/ai_workbench.py` | 写死 `TUSHARE_TOKEN`、BaoStock、旧单 `read()` 示例 | 替换为新分接口黄金模板、通用 `env_requirements` 规则、参考实现仓库指引 |
| `quantide/service/ai_quote_tools.py` | 未说明开源参考实现仓库需借鉴其底层协议接入 | 补充“文档网址 / 参考实现仓库均可借鉴接入，不得以非在线端点拒接”通用指引，清理不必要厂商特判 |
| `skills/millionaire-provider-authoring/SKILL.md` 及 `.github/skills/...` | 旧单 `read()`、Tushare/AxData 固定指引、旧列名 | 同步更新为通用 7 接口契约、参考实现指引与当前 schema（两份镜像保持字节一致） |
| `quantide/config/settings.py`、`provider_env.py`、`/system/datasource/` | 仅支持 `TUSHARE_TOKEN` | 新增通用自定义数据源 Secret 配置存储、Web 设置区及 AI 会话直达链接闭环 |

---

## 3. 目标设计方案

### 3.1 总原则
1. **Millionaire 只规定标准**：标准数据集清单、准入策略、schema、分接口协议、缺失/单位/时间/PIT 语义、风洞与注册门禁、凭据安全原则。
2. **模型负责探索数据源**：模型根据用户确认过的公开文档或开源参考实现仓库，自行分析接口、字段、分页与限流，不得依赖内置厂商配方。
3. **一品种一接口（7 个标准方法必须全部实现）**：Provider 必须实现全部 7 个标准数据集方法；即使两个品种来自同一上游 API，Provider 端也必须分成两个方法返回各自标准 schema（内部可共享节流 fetch helper）。
4. **全量准入或拒接（5 必交 + 2 可选可返空）**：5 个核心必需数据集任一不能交付即不合格、拒绝接入；2 个可选数据集（`bars:30m`、`st_status`）接口必须实现，源能提供就必须交付真实数据并过风洞，确认不提供/无权限时允许返回标准空表并注明原因，不阻断接入。
5. **接口拆纯 + 写时原子合表物化（为读优化）**：Provider 端日线只返回纯 OHLCVA；平台层在同步落盘时按 `(date, asset)` 一次性合表，原子写入固定列集的月分区宽表 `data/bars/daily`，确保下游回测与因子读取零 Join、可享受 Parquet 列裁剪、绝不出现半截行或混合列分区。
6. **不考虑旧 Provider 迁移**：直接采用单一干净的新分接口契约，不编写旧单 `read(request)` 兼容适配器。

---

### 3.2 标准数据集与 7 个分数据集接口契约

`quantide/data/datasets/schema.py` 作为公开契约的单一事实入口（若为满足 `docs/quality.md` 文件长度门禁，可拆内部 `_interfaces.py` 并由 `schema.py` 统一导出）：

| 数据集 ID | 必须实现的抽象方法 | Provider 输出内容 | 准入策略 | 返回空表规则 |
| --- | --- | --- | --- | --- |
| `calendar` | `read_calendar(request)` | 交易所日历（`exchange` 用 `SSE/SZSE/BSE`） | **必需（缺则拒接）** | 不允许为空 |
| `security_list` | `read_security_list(request)` | PIT 证券主数据（上市/退市/类型） | **必需（缺则拒接）** | 不允许为空 |
| `bars:1d` | `read_bars_1d(request)` | **日线纯 OHLCVA**（原始未复权价，不含 `adjust/up_limit/down_limit/is_st`） | **必需（缺则拒接）** | 不允许为空 |
| `adj_factor` | `read_adj_factor(request)` | 独立累计乘性复权因子（不得用 `1.0` 填未知） | **必需（缺则拒接）** | 不允许为空 |
| `limit_price` | `read_limit_price(request)` | 独立权威涨跌停价（不得推算/伪造） | **必需（缺则拒接）** | 不允许为空 |
| `bars:30m` | `read_bars_30m(request)` | **30 分钟纯 OHLCVA**（原始未复权价，上海时区闭合槽位） | **可选（接口必实现）** | 仅确认数据源不提供或无权限时允许返回 `empty_frame("bars:30m")` 且填报 `unavailable_reasons["bars:30m"]` |
| `st_status` | `read_st_status(request)` | 独立 PIT 历史 ST 状态 | **可选（接口必实现）** | 仅确认数据源不提供或无权限时允许返回 `empty_frame("st_status")` 且填报 `unavailable_reasons["st_status"]` |

关键约定：
- `ProviderPlugin` 改为接收实现了全部 7 个方法的接口对象（如 `provider: DatasetProviderInterface` 或显式绑定的 7 个方法）以及可选 `unavailable_reasons: Mapping[str, str] = ()`。
- 加载与静态校验（`discovery.py`、`ports.py`）：
  - 缺少 7 个方法中的任意一个 → 明确拒绝加载（`invalid_provider_interface`）；
  - 5 个必需数据集未在 `capabilities` 中声明或被放入 `unavailable_reasons` → 明确拒绝（当前不允许部分接入）；
  - 可选数据集（`bars:30m`、`st_status`）：
    - 若未列入 `unavailable_reasons`：必须进入风洞并交付真实数据通过验证（若此时返空，判 `INCONCLUSIVE/FAIL`，防止静默跳过）；
    - 若列入 `unavailable_reasons`（非空原因说明，区分“数据源不提供/无权限/无法构成 PIT”）：调用对应方法仍须合法返回对应 `empty_frame`（不抛错），风洞将其标记为 `NOT_APPLICABLE` + 警告提示，不阻断接入；
    - 特别规定：当新源 `bars:30m` 不可用（返空）时，切换启用新源**不得切掉或覆盖既有 30 分钟线数据源（如 BaoStock）**，仅给出 `daily_only` 提示；`st_status` 不可用时，不写入 ST（`is_st` 保持 NULL）并给 ST 警告，绝不用 `bars:1d` 伪造 ST。
- `security_history` 本轮不列入 7 个必实现准入接口，不阻断接入（保留其 schema 定义供已有内置测试使用）。

---

### 3.3 AI 提示词、工具描述与 Skill 通用化

1. **彻底去厂商化**：清除 `PROVIDER_PROMPT`、`provider_contract()`、`ai_provider_tools.py`、`ai_quote_tools.py`、`skills/millionaire-provider-authoring/SKILL.md`（及 `.github/skills/...` 镜像）中的所有具体厂商 API 配方、字段映射与默认环境变量硬编码。
2. **参考实现仓库指引（历史 + 实时两套提示词同步增加）**：
   - 明确说明：用户给出的 URL 可能是官方接口文档，也可能是开源封装库或参考实现仓库；若是后者，必须阅读其源码与请求协议，借鉴它访问底层数据源的方式编写标准接入方案或插件，**不得以“该项目本身不是在线数据端点”为由拒绝接入**。
3. **通用能力核查与工程原则**：
   - 编码前按 7 个标准接口逐一核查数据源能力；可选数据集能提供则必须实现并过风洞，确认不提供/无权限时返回标准空表并在 `unavailable_reasons` 写明原因。
   - 若数据源支持按交易日或批量接口获取全市场/多证券数据，优先按交易日批量请求，避免逐证券循环；合理分页、节流，尊重限频。
   - 凭据只通过 `env_requirements` 声明变量名；禁止在代码、日志、对话中索要或写入密钥。
4. **防回归测试**：
   - 自动化单测断言历史提示词、契约文本与 Skill 不含具体第三方厂商接口配方。

---

### 3.4 通用自定义数据源 Secret 配置与 AI 会话闭环

1. **凭据存储（`quantide/data/datasets/provider_secrets.py` + `provider_env.py`）**：
   - 在配置目录下持久化自定义数据源凭据映射（如 `provider-secrets.json`，权限 `0600`，原子写入，仅存 `env_name -> secret_value` 或按 provider 作用域映射；为保持简洁直观且避免与不同 provider 共用同名变量冲突，支持按 `ENV_NAME` 键值保存，并保留对已有 `TUSHARE_TOKEN` 配置项的向后兼容读取）。
   - 子进程注入：仅向隔离的 Provider 子进程注入该插件在 `env_requirements` 中显式声明的变量名对应值（最小权限原则，不把全部密钥全量暴露给无关插件！）；任何日志、错误信息、页面回显、AI 上下文中**绝不出现明文密钥**。
2. **Web 设置 UI（「系统维护 → 系统设置 → 数据源」`/system/datasource/`）**：
   - 新增「自定义数据源凭据（Secret）」卡片（锚点 `#provider-secrets`，管理员权限保护）：
     - 展示已配置的变量名列表与掩码状态（如 `已设置（****1234）`），支持更新、删除；
     - 提供新增/保存表单（变量名 + 凭据值，密码框输入），支持通过 URL 查询参数 `?secret_names=VAR1,VAR2#provider-secrets` 自动预填待配置的变量名，用户只需填入值并点击保存即可。
     - 严格遵循 `docs/ui.md` 样式规范（次要表内操作使用 `q-btn q-btn--sm q-btn--ghost`）。
3. **AI 会话闭环（`ai_agent.py` + `factors_studio.py`）**：
   - 当风洞或预检返回 `code="missing_env"`（携带缺失变量名列表 `missing_vars`）时：
     - 会话不消耗自动修复轮次，状态进入 `awaiting_input`（等待用户补充凭据，而非冷冰冰的失败）；
     - 助手消息与卡片直接展示交易员易懂的说明、缺失的凭据项名称，以及可点击直达链接：`/system/datasource/?secret_names=...#provider-secrets`（「前往数据源设置填写凭据」）；
     - 用户在设置页保存后回到 AI 会话点击继续/发送“已配置”，风洞自动注入已保存的凭据继续运行。

---

### 3.5 风洞校验、接入预检、复权换算与平台原子合表落盘

1. **风洞校验（`wind_tunnel.py`、`compare.py`）**：
   - 按 7 个独立方法分别请求并校验对应数据集，样本集沿用 `v3`（仅按样本集 `assets` 与日期范围请求）。
   - **`adj_factor` 样本期乘性连续性校验**：在风洞 L2 阶段（仅 13 只样本股，零额外网络请求），除现有非空/正数校验外，逐样本股计算 `r(t) = f_new(t) / f_old(t)`，取中位数 `k`，校验 `max |r(t)/k - 1| <= 1e-4`。借此拦截单次除权因子、未累乘因子、倒数因子或动态前复权因子。
   - **可选数据集校验**：`bars:30m`、`st_status` 若在 `unavailable_reasons` 中声明不可用，验证对应方法返回合法空表后标记 `NOT_APPLICABLE` 并记录原因；否则正常走 L1/L2/L3 全校验。
   - **数值容差保持不变**（`PRICE_ABS_TOLERANCE=1e-9`、`VOLUME_ABS_TOLERANCE=1e-9`、`AMOUNT_RELATIVE_TOLERANCE=1e-6`），继续保留已验证的 `minor_only` 轻微取整差异人工确认接受机制。

2. **覆盖率预检与复权预检解耦（`provider_preview.py`、`factor_switch.py`）**：
   - **覆盖率预检**：只校验 5 个必需接口全部声明并过风洞（+ 2 个可选接口的可用/不可用状态），必要时仅做有界小样本探活，**严禁把本地 5,636 只全量资产传给 `bars:1d`**。预览异常需结构化记录到服务日志（不含密钥）。
   - **复权换算预检与执行**：
     - **只调用 `read_adj_factor`**，完全不调用 `read_bars_1d` / `read_limit_price` / `read_st_status`。
     - 筛选需拼接资产：读取本地旧日线 `(asset, date, adjust)`，**跳过在本地全局最新交易日之前已退市（不再产生新数据）的资产**（在计划中记录跳过数量供诊断）；对仍在市/需拼接资产，取各自最后有旧复权因子的交易日 `t_a`。
     - 按 `t_a` 分组向 `read_adj_factor` 发出单日请求 `DatasetRequest(dataset="adj_factor", markets=..., assets=该日资产, start=t_a, end=t_a)`；
     - 校验 `f_new(t_a)` 为有限正数，计算 `k_a = f_new(t_a) / f_old(t_a)`；
     - 切换事务中仅改写对应资产旧行的 `adjust *= k_a`（带备份与失败回滚）；任何在市资产缺失或非正因子直接拒绝切换，绝不用 `1.0` 填充。
     - `factor_switch.py` 取消全市场全重叠窗口残差阻塞门禁，切换为“最后重叠日单点换算”（全区间连续性已由风洞 13 股样本前置担保）。

3. **平台层写时原子合表物化（`store.py`、`provider_sync.py`）**：
   - 为满足量化“一次写入、多次读取”的性能诉求，本地 `data/bars/daily` 继续保持**统一固定列集的月分区物化宽表**（读时零 Join，兼得 Parquet 列裁剪）。
   - 同步新日期写入 `data/bars/daily` 时，由平台层依次调用 `read_bars_1d`、`read_adj_factor`、`read_limit_price`（以及若 `st_status` 可用则调用 `read_st_status`），在内存中按 `(date, asset)` 合表齐备后原子写入目标月分区：
     - 必需列（OHLCVA + 有效正数 `adjust` + `up_limit`/`down_limit`）缺一拒绝落盘，**绝不写入半截行，绝不用 `1.0` 替代缺失复权因子**（同时清理/收紧此前 `DailyBars._normalize_bar_schema` 中静默补 `1.0` 的兜底，避免掩盖缺失）；
     - 统一固定分区列集，彻底杜绝跨月分区列数不一致问题。
   - `bars:30m` 可用时写入 `data/bars/minute30`；不可用（返空）时不覆盖或禁用原有 30 分钟线数据源。

---

## 4. 分阶段实施计划（交由 Claude Code 实施，协调者 Review 与验收）

- **Phase 1：分接口契约 + 风洞复权校验 + 预检/复权解耦 + 原子合表落盘**
  - 改动范围：`schema.py`（及内部拆分）、`ports.py`、`discovery.py`、`builtin.py`、`builtin_fetch.py`、`compare.py`、`wind_tunnel.py`、`provider_coverage.py`、`factor_switch.py`、`provider_preview.py`、`provider_service.py`、`provider_runner.py`、`provider_sync.py`、`store.py`、`daily_bars.py` 及对应单测。
- **Phase 2：通用自定义 Secret 存储/UI/会话闭环 + 提示词与 Skill 全面泛化（含参考实现指引）**
  - 改动范围：`provider_secrets.py`（新增）、`provider_env.py`、`settings.py`、`datasource.py`、`provider_panel.py`、`ai_agent.py`、`factors_studio.py`、`ai_workbench.py`、`ai_provider_context.py`、`ai_provider_tools.py`、`ai_quote_tools.py`、`skills/millionaire-provider-authoring/SKILL.md`（及 `.github` 镜像）、相关文档与单测。
- **Phase 3：源码 Patch 同步 Mini-two 与端到端真机验收**
  - 验证：① 开源参考实现仓库（AxData）实时行情接入不再拒接；② 需凭据的历史数据源走完 `missing_env` → `/system/datasource/#provider-secrets` 填密 → 回到会话继续 → 7 接口风洞（含复权连续性）→ `read_adj_factor` 极速预检无全量日线重拉 → 原子合表写入与下游读取。

---

## 5. 验收硬门禁

1. **分接口契约**：7 个标准方法全部定义在 `schema.py` 公开契约中；少实现任一方法即拒载；5 必需缺一拒接；`bars:30m`/`st_status` 确认不可用时返空且带 `unavailable_reasons` 放行，未声明不可用却返空判不通过；无任何旧单 `read()` 兼容代码。
2. **风洞复权连续性**：在 13 只样本股上，单次事件因子/未累乘因子/倒数因子被 L2 拦截 `FAIL`，合法累计乘性因子通过。
3. **预检与切换回归**：5,636 股本地数据下，覆盖率预检不拉全量 `bars:1d`；复权预检与换算只调 `read_adj_factor`、只查在市资产最后重叠日、自动跳过已退市股、不触发限频与 OOM；切换失败完整回滚。
4. **原子合表与读性能**：写入 `data/bars/daily` 的分区保持固定统一列集、不写半截行、不静默补 `adjust=1.0`，`DailyBars` 与内置因子/策略直接零 Join 读回。
5. **通用 Secret 闭环**：在 `/system/datasource/` 可增删改任意变量名 Secret（权限 `0600`、掩码显示、最小权限按 `env_requirements` 注入、无明文泄露）；AI 遇 `missing_env` 直接给带预填参数的设置链接，用户配完回来可继续跑通。
6. **提示词泛化与参考实现**：回归测试确保提示词与 Skill 无具体厂商配方；真机验证参考实现型开源仓库（如 AxData）可借鉴底层协议正常生成接入方案，不再拒接。
7. **质量与布局门禁**：受影响单测、`scripts.check_quality`、`mypy quantide`、`scripts.artifact_paths --check-layout` 全部 PASS。
