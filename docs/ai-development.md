# 用 AI 辅助编写因子、数据源和策略

不会写 Python，也可以用自然语言指挥 AI 完成“写代码 → 过风洞验证 → 跑回测/研究”的完整工作流。Millionaire 在框架底层接管了数据时间窗、复权口径、预热窗口、T+1 与涨跌停边界，并给 AI 配备了受控工具沙箱和三座确定性风洞：**只放行经过验证的代码，把未来函数与作弊实现挡在门外**。

---

## 能力全景：AI 能帮你写什么？

在网页端顶部导航点击 **因子 → AI 写因子**（地址 `/factors/studio`）即可打开 **Web AI 三工坊**；同一个工作台通过右侧新建按钮即可切换三种能力：

| 能力 | 网页入口（右侧栏按钮） | 生成目录与产物 | 自动验证门禁 | 通过（`PASS`）后可直接做什么 |
| --- | --- | --- | --- | --- |
| **AI 写因子** | **＋ 新建会话**（默认，`/factors/studio`） | `factor_dir` 下的单文件因子插件 | 烟雾预检 + 五步**因子风洞** + 正交性查重 | 查看 1/3/5 日 RankIC 与十分位收益、一键**开启每日自动跟踪**、**加入因子组合做消融回测** |
| **AI 写数据源** | **＋ 新建数据源会话**（`/factors/studio/?kind=data_provider`） | `provider_dir` 下的单文件 Dataset Provider | AST 模块白名单 + L1–L3 **数据风洞** | 注册并启用自定义数据源（含 D-42 30m/日线一致性检查），自动同步样本覆盖 |
| **AI 写策略** | **＋ 新建策略会话**（`/factors/studio/?kind=strategy`） | `strategy_dir` 下的策略文件 | S1–S5 **策略风洞** | 在工作台查看回测结果与门禁状态，到回测报告页用本地行情重检通过后转入仿真 |

![Web AI 工坊与风洞证据卡片](assets/ui-ai-studio.png)

工坊在本地渲染 AI 回复中的 Markdown 表格、数学公式、Mermaid 图和带语法高亮的代码块。重新打开会话时也会渲染历史回复。图形无法解析时可以直接阅读源码；回复中的原始 HTML 不会作为网页执行。

> **可选配置**：跳过 AI 配置完全不影响手工编写、传统回测、内置因子研究与审计功能；需要对话生成能力时再花 1 分钟接入大模型即可。

---

## 第一步：1 分钟配置大模型

任选下面三个入口之一填写大模型连接信息（仅需配置一次，全局复用）：

1. **首次初始化向导**：安装启动后在向导第 4 步填写；当时点跳过也没关系，随时可补配。
2. **首次打开 Web 工坊**：点击 **因子 → AI 写因子**（`/factors/studio`），未配置时页面会直接显示内置配置卡。
3. **系统设置页**：顶部/侧栏进入 **系统维护 → 系统设置 → AI 助手**（`/system/ai`）。

### 填写与连接要点

- **支持哪些模型服务**：支持任何 OpenAI 兼容端点——包括 **DeepSeek**、**通义千问 DashScope**、**OpenAI**、**本地 Ollama**，或 **LiteLLM / vLLM / One-API** 等自建网关（要求服务端支持函数/工具调用，即 Tool Calling）。
- **只需填 Base URL + API Key**：界面不再要求手工区分 Chat Completions 还是 Responses 协议——系统会自动探测可用协议；Base URL 与 API Key 就绪后会自动拉取 `/models` 列表供下拉选择（也可以手动输入模型名）。
- **测试并保存**：点击 **「测试连接并保存」**（向导/工坊内还提供 **「保存并开始」**）；探活通过后会自动保存，所有页面、日志与导出内容中的 API Key 都会脱敏显示。
- **macOS 局域网提示**：如果你把 Base URL 指向局域网内的 Ollama/vLLM 机器，探测与请求都由服务端进程 `MillionaireService` 发起而非浏览器。首次弹出 macOS“本地网络”权限询问时请点允许；若误点拒绝，可到 **“系统设置 → 隐私与安全性 → 本地网络”** 重新开启。

---

## 第二步：三条手把手上手路径

下面每一步都给出了系统中的**真实按钮名称**与**可直接复制粘贴的示例提示词**。

### 场景 1：AI 写因子（推荐新人从这里开始）

从想法到拿到通过检验的新因子，只需要 3 分钟：

1. **打开会话**：进入 **因子 → AI 写因子**，点击右侧 **「＋ 新建会话」**。
2. **复制输入示例提示词**（支持 `Shift+Enter` 发送、`Enter` 换行）：

   > 写一个 20 日缩量反转因子（vol_shrink_rev_20d）：近 20 个交易日跌幅越大、且最近 5 日平均成交量相对 20 日平均成交量越萎缩的股票，因子值越高。严格按证券分组计算（禁止跨股票泄露），前 20 个交易日输出 null 预热，不得出现 NaN 或 Inf，跑通因子风洞并计算 1/3/5 日 RankIC。

3. **看懂实时卡片结果**：AI 会调用受控工具链依次推进，界面按步骤吐出结构化卡片（无需自己翻日志）：
   - **理解因子想法**：确认字段、周期与预期输出；
   - **生成插件并烟雾预检**：写入 `factor_dir` 并自动运行隔离预检；代码默认放在 **「查看生成代码（默认折叠）」** 中，新手不必展开也能先看结论；
   - **因子确定性风洞体检**：检查未来数据扰动、跨证券隔离、确定性与预热。若显示绿色 **`PASS`**，代表代码通过反作弊体检，下方会附上**「最高相关现有因子」**的查重提示，避免重复造轮子；若 **`FAIL`**，卡片会直接指出**「首次差异」**（具体日期、证券、期望与实际值），系统最多自动修复 **3 轮**；如果 3 轮后仍未全过，页面会出现 **「继续自动修复（再试 N 轮）」** 与 **「重试本轮」** 按钮，可一键接着修，不必重写需求。
   - **前瞻收益 IC 与十分位检验**：仅当风洞为当前指纹 `PASS` 时，工坊才允许运行研究，展示 `RankIC`、`ICIR`、高低组收益差（第 10 组减第 1 组，未年化）与 **「证券池与数据质量」** 摘要。
4. **一键把好因子用起来**：`wind_tunnel` 卡片下方提供三个现成按钮：
   - **「开启每日自动跟踪」**：每天行情维护后自动刷新最新 RankIC 与分组表现；
   - **「加入因子组合做消融回测」**：基于预设自动做 LightGBM 基准 vs 加入新因子的对比回测，直接给出年化超额、换手变化与 **SHAP** 贡献排名；
   - **「查看因子详情页 →」**：跳转到完整图表页查看 RankIC 时序、第 1 组至第 10 组的前瞻收益柱状图与持有期衰减。

---

### 场景 2：AI 写数据源（把自有数据接进平台）

如果你手头有本地 CSV、内部数据库或第三方扩展字段（如财务评分、事件状态、行情补充列），不用自己研究框架存储格式，让 AI 接成规范 Dataset Provider 即可：

1. **打开数据源专用会话**：在 `/factors/studio` 右侧栏点击 **「＋ 新建数据源会话」**（对应地址 `/factors/studio/?kind=data_provider`）。
2. **复制输入示例提示词**（示例：把本地 `st_status` 数据接入平台）：

   > 把本地 `/path/to/my_st_archive.csv`（包含 date、asset、is_st 三列）接入为自定义数据源插件，只提供 `st_status` 数据集，过滤非沪深标的并把当日变更统一对齐到收盘前可用，通过数据风洞与静态扫描后注册启用。

3. **5 工具自动闭环**：AI 数据源工坊只开放 `write_provider_plugin`、`run_provider_wind_tunnel`、`register_provider`、`enable_provider`、`sync_provider_sample` 五个受控工具。它会自动检查：
   - **AST 模块白名单静态扫描**：禁止插件绕道读取框架内部路径或样本答案；
   - **L1–L3 数据风洞**：在样本与日期边界上核对字段类型、时间对齐（禁止未来可见）、缺口与重复；
   - **一致性与样本同步**：注册并启用后，若涉及 `bars:1d`/`bars:30m` 会自动附带 D-42 30m/日线一致性检查报告。完成后可到 **系统维护 → 系统设置 → 数据源** 页面统一查看状态与同步范围。

---

### 场景 3：AI 写策略（从规则想法到策略风洞 PASS）

有清晰的择时或选股规则想验证？可以让 AI 直接写成可运行的规范策略并先过一轮离线规则排查：

1. **打开策略专用会话**：在 `/factors/studio` 右侧栏点击 **「＋ 新建策略会话」**（对应地址 `/factors/studio/?kind=strategy`）。
2. **复制输入示例提示词**（示例：30 分钟放量突破策略）：

   > 写一个 30 分钟放量突破策略：只在已闭合的 30 分钟 bar 上计算信号（不得读取形成中的 bar），当标的收盘价创近 20 根 bar 新高且当前 bar 成交量大于前 20 根均量的 1.5 倍时按 next_open 口径等权买入，最多持有 5 只，单只持仓不低于 2 个交易日再轮出，通过策略风洞并运行一次回测。

3. **3 工具自动闭环与进入仿真**：
   - AI 策略工坊通过 `write_strategy_plugin`、`run_strategy_wind_tunnel`、`run_strategy_backtest` 生成代码到 `strategy_dir`，跑通策略风洞（S1–S5：烟雾预检、未来截断一致性、人工小样本账户对拍等）并运行回测。
   - **从研究走向仿真（重要）**：AI 策略工坊先使用离线样本完成验证；真正要把策略投入**仿真交易**，前往 **策略 → 回测报告** 点击「转仿真运行」。官方内置策略且只用内置因子时发布认证直接放行；用户策略或叠加外部自定义因子时需一次结构身份匹配的策略风洞 `PASS`（可在 Web 报告页「在本地行情上重检」或 `millionaire strategy check` 完成）。此后更换合法区间、本金或费用无需重跑。

---

## 第三步：如何给 AI 提更稳的需求（通用小技巧）

AI 写因子和策略偶尔卡在“猜参数”或“漏掉交易约束”，养成下面 4 个习惯能大幅减少反复修改：

1. **把边界说清楚**：尽量注明**输入字段及复权/单位**（如后复权收盘价）、**周期**（`1d` / `30m` / `1M`）、**预热长度**（前 N 行填 null）、**何时可用**与**缺失/停牌处理**。如果已经有手算例子，直接贴 2 只股票几行数字效果最好。
2. **一次只改一件事**：先保持基准参数与周期不动，每次只新增一个因子或修改一条规则，再用同一时间区间做对照，这样消融回测与 SHAP 归因才看得清真实增量。
3. **养成检查“证据”而不是只看“已通过”的习惯**：不要只因为回测曲线赚钱、模型跑通或 SHAP 有图就当成没问题。学会看这 5 项证据：
   - 预热期是否全为 `null`、跨证券有没有串数；
   - 未来扰动/截断测试有没有通过（确保决策时刻之后的行情没泄露进计算）；
   - 人工小样本账户对拍是否核对过费用、T+1、涨跌停与重复委托；
   - 源码/配置/行情改动后指纹徽章是否已重新验成 `PASS`（而非拿着旧的 `STALE` 结果）；
   - 失败时优先看卡片给出的**首次差异（日期、证券、期望值、实际值）**。
4. **随时停下与超时机制**：Web 工坊在发送新消息时会创建独立轮次代际，即使上一轮慢返回结果更晚回来也会自动丢弃，不会污染当前对话；生成或计算过久时点 **「停止」** 即可取消模型请求和受控子进程。单次模型请求的 HTTP 超时与风洞/研究子进程预算分开计算，调小模型等待超时不会误伤正常的因子回测计算。

---

## 进阶：接入外部 Coding Agent 与 CLI 闭环

习惯在 IDE 或终端中使用 **Claude Code、Cursor、GitHub Copilot** 等外部 Coding Agent 的用户，可以把仓库根目录的 `skills/` 目录（或同内容的 `.github/skills/` 镜像）挂载为项目技能。外部 Agent 会直接调用本地 `millionaire` CLI（底层复用与 Web 工坊同一套确定性服务），并按硬性工程纪律输出机器可核验的 `--json` 证据包：

### 1. 官方因子研究闭环（`skills/millionaire-factor-mining/SKILL.md`）

标准流程为：**写单文件因子插件 → `factor check` 过风洞 → 查正交性 → `factor study` 看 IC → 消融对比**。`factor check --json` 具有稳定退出码：`0` 成功（`PASS`）、`2` 参数/契约错误、`3` 风洞 `FAIL`、`4` 数据/证据不足。外部 Agent 不得修改风洞阈值或截断点来绕过 `FAIL`，且研究 CLI 不会影响运行中的仿真账户指针。

### 2. 官方数据源接入闭环（`skills/millionaire-provider-authoring/SKILL.md`）

标准流程如下（`sync` 当前支持写 `st_status`、`limit_price`、`adj_factor`、`security_history` 等扩展数据集；启用 `bars:*` 时会自动触发 D-42 30m/日线一致性检查）：

```bash
millionaire provider init my_st --dataset st_status --market SH,SZ --json
millionaire provider check my_st --json
millionaire provider register my_st --json
millionaire provider enable my_st --dataset st_status --market SH --json
millionaire provider sync my_st --start 2024-01-01 --end 2024-12-31 --json
```

字段语义与时间对齐规则见[数据集与 Provider](data-providers.md)，校验细则见[数据风洞](data-wind-tunnel.md)。

### 3. 官方策略编写与风洞闭环（`skills/millionaire-strategy-authoring/SKILL.md`）

内置 A 股防踩坑清单（T+1 可卖时点、`next_open` 防重复挂单、禁止读取未闭合 forming bar、涨跌停拒单、跨周期对齐、防标签泄漏），标准命令序列为：

```bash
millionaire strategy check LightGBM30mStrategy --start 2024-01-01 --end 2024-12-31 --json
millionaire strategy init my_breakout --template rule_30m --json
millionaire backtest run --strategy my_breakout --start 2024-01-01 --end 2024-12-31 --json
millionaire strategy check --backtest <portfolio_id> --json
```

> 说明：`strategy check <策略名>` 面向内置策略类名；自定义用户策略需先运行回测再用 `--backtest <portfolio_id>` 重检。具体检查项、源码离线审计扩展与多周期对照规则详见[多周期机器学习策略](multi-interval-strategies.md)、[策略风洞](strategy-wind-tunnel.md)与[策略与因子审计](strategy-audit.md)。

### 4. 导出官方技能到外部 Agent 目录

官方因子研究技能随程序内嵌（只读），并声明 `skill_version`（等于当前应用版本）与 `plugin_api_version`（该技能依赖的插件契约版本）。仓库根目录的 `skills/millionaire-factor-mining/SKILL.md` 与 `.github/skills/` 镜像字节一致，可直接挂载；也可以让程序把同一份内容导出到指定 Agent 技能根目录：

```bash
# 导出到项目级默认目录（./.github/skills/millionaire-factor-mining/）
millionaire skill install --json

# 导出到指定 Agent 技能根目录（其下创建 millionaire-factor-mining/）
millionaire skill install --target ~/.claude/skills --json
millionaire skill install --target ~/.config/opencode/skills --json
```

`status` 为 `INSTALLED`（首次写入）、`UNCHANGED`（已存在且已满足当前 `skill_version` 与 `plugin_api_version` 契约，不重写）或 `UPDATED`（覆盖旧版本，并在 `previous_skill_version` 报告被替换的版本）；目录不可写时为 `TARGET_UNAVAILABLE` 且退出码 `5`。`skill_version` 已是最新但 `plugin_api_version` 落后（或缺失）的副本判定为过期，会被重写为 `UPDATED`，因此按诊断给出的下一步命令重跑一次即可清除告警；已满足契约或比随包版本更新的副本保持 `UNCHANGED`，不会被降级。只写 `millionaire-factor-mining/` 子目录，同目录下的其它第三方技能不会被读取、覆盖或删除；也不允许导出到 Millionaire 源码目录。目标路径（含祖先目录）出现用户可控符号链接、或目标 `SKILL.md` 不是普通文件（FIFO、设备、叶子链接）时拒绝读写并返回 `SKILL_TARGET_NOT_OWNED`；只放行操作系统自身的根别名（如 macOS 的 `/tmp`、`/var`）。

升级后，程序内嵌技能随 `current` 一起更新，但外部副本不会由安装器改写。`millionaire doctor` / `millionaire migrate check` 会比对已导出副本的 `skill_version` 与 `plugin_api_version`，落后时输出 `SKILL_OUTDATED` 警告与可直接执行的下一步命令 `millionaire skill install --target <path>`。该命令按当前平台的 shell 引用路径（POSIX 使用 `shlex.quote`，Windows 建议 PowerShell 单引号），因此带空格、引号或 shell 元字符的目录会作为单个参数传递。该警告不影响 `ok`、不改变退出码、不阻断服务启动；诊断只读取已登记根目录与随包技能，遇到符号链接或非普通文件时不下结论、不读取。

导出成功后，程序会在已初始化的配置目录记录一份 `skill-targets.json`：它是**本机 Agent 导出目的地登记**（只保存导出根目录字符串），不包含任何技能内容，供上述诊断扫描使用。登记发生在任何一次成功的显式导出之后，包括 `UNCHANGED`：恢复到新 profile 后，即使外部副本已是最新，重跑一次 `skill install --target <path>` 即可重新登记该根；已登记且内容相同的根不会重复改写。配置目录尚未初始化时不写任何文件。登记使用独占创建的临时文件原子替换，不会删除或覆盖未证明属于本次调用的临时文件。
