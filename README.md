# Millionaire

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776ab.svg)](pyproject.toml)
[![Platform](https://img.shields.io/badge/Platform-macOS%20ARM64%20%7C%20Ubuntu%20x86__64%20%7C%20Windows%20x64-475569.svg)](docs/native-installation.md)
[![Docs](https://img.shields.io/badge/Docs-Online-0891b2.svg)](https://zillionare.github.io/millionaire/)
[![Releases](https://img.shields.io/github/v/release/zillionare/millionaire?display_name=tag&label=Releases)](https://github.com/zillionare/millionaire/releases)

> **会说话，就能做量化。**
> AI 帮你写因子、接数据、做策略，确定性风洞守住回测底线。

![Millionaire 四大差异化支柱](docs/assets/four-pillars.svg)

MIT 开源社区版（CE）｜包名与命令 `millionaire` · Python 导入名 `quantide` · [在线文档](https://zillionare.github.io/millionaire/) · [GitHub Releases](https://github.com/zillionare/millionaire/releases)

## 为什么是“AI + 三座确定性风洞”

写量化最容易踩的坑不是公式算不出数字，而是**未来函数、数据源静默失真、回测与仿真各跑一套逻辑**。Millionaire 用对话式工作台降低门槛，同时在因子、数据和策略进入研究或仿真前立起三道自动化门禁：

| 支柱 | 解决什么问题 | 核心机制与边界 |
| --- | --- | --- |
| **AI 因子工坊与三工坊** | 把自然语言变成规范插件 | 在 Web `/factors/studio` 用中文描述想法，同一会话内核可切换写**因子**、**数据源 Provider** 与**策略**；受控工具链自动写单文件、跑预检、失败按首次差异最多自动修复 3 轮。 |
| **三座确定性风洞** | 拦住前瞻与作弊实现 | **因子风洞**（扰动/隔离/确定性/预热/人工样本）、**数据风洞**（L1–L3 + AST 模块白名单）、**策略风洞**（S1–S5 仿真硬门禁）。输出五态徽章（`PASS` / `FAIL` / `INCONCLUSIVE` / `STALE` / `UNVERIFIED`），改代码、参数或行情即变 `STALE`。 |
| **多周期 LightGBM 与 SHAP** | 评估因子组合与单笔归因 | 内置日线 `LightGBM1DStrategy`、30 分钟 `LightGBM30mStrategy` 与月线 `LightGBM1MStrategy`；日线与 30 分钟支持保存因子组合预设（1M 预设延至 v0.6），日线提供基准/变体消融回测与单笔选股 **SHAP** 决策归因（30m/1M 延至 v0.6）。 |
| **三模式一致与 Shadow-Run** | 防止“回测好看、实盘走样” | 回测、仿真、独立 HTTP 模拟柜台复用同一 Broker 接口；进仿真前须以本地行情通过策略风洞（`PASS`）并显式使用 `next_open`。仿真按实时行情推进，**Shadow-Run** 按收盘日线或 30 分钟 8 个闭合槽位独立回放并持续对照，服务升级或指纹变化后重启核验不匹配时降级为 `blocked`。 |

### 界面一览

| Web AI 三工坊（自然语言写因子 · 风洞 PASS · IC 检验） | 回测报告与策略风洞（收益曲线 · 仿真门禁 PASS） |
| :---: | :---: |
| ![Web AI 三工坊界面](docs/assets/ui-ai-studio.png) | ![回测报告与策略风洞页面](docs/assets/ui-backtest-report.png) |

| 因子研究与追踪（RankIC 时序 · 十分位平均前瞻收益） |
| :---: |
| ![因子研究详情与追踪图表](docs/assets/ui-factors-report.png) |

## 3 分钟免 Token 上手

不要求先写 Python，没有 Tushare token 也可以开始：

1. **安装并启动服务**：从 [GitHub Releases](https://github.com/zillionare/millionaire/releases) 下载对应平台安装包（支持 macOS ARM64、Ubuntu x86_64、Windows x64；未签名包的 SHA-256 校验与系统放行见[原生安装](docs/native-installation.md#先校验再放行)），或在源码目录执行 `python3.13 scripts/install.py --ml30m` 后运行 `.venv/bin/millionaire --open`。
2. **完成向导初始化（免 Token 可用）**：浏览器打开 `http://127.0.0.1:8130`，首次访问需自行设定管理员密码（无默认密码）：
   - **第 4 步（可选 AI 助手）**：接入 OpenAI 兼容服务（DeepSeek、通义千问、OpenAI、本地 Ollama 或自定义网关）；也可一键跳过，不影响回测与传统因子研究。
   - **第 5 步（历史数据源）**：可选 Tushare（需 token 与对应权限）或 **BaoStock（免 Token 沪深历史日线，联网按所选区间下载）**；30 分钟线默认选中 `example_pool`（核心日线就绪后自动拉取 30 只示例标的近 1 年 30 分钟线并做 30m/日线一致性检查，也可改选全部沪深或暂不下载）。
   - **第 6 步（实时行情）**：有 Tushare `rt_k` 权限时自动选用；否则可选暂不启用，或启用一次固定 **30 天腾讯演示行情**（默认关闭，到期自动停用，不随升级/重启续期）。
3. **体验 AI 写因子与第一笔回测对照**：在左侧菜单打开 **因子 → AI 写因子**（`/factors/studio`）让 AI 生成第一个因子并自动过风洞；再到 **策略** 页运行内置示例回测，在报告底部完成本地行情重检拿到 `PASS` 后，即可点击转入仿真并在 `/tracking/<账户ID>` 观察 **Shadow-Run**。

> **安装后日常控制**：macOS 自动显示菜单栏 **M** 控件，Windows 自动显示系统托盘控件，Ubuntu 桌面提供窗口控制器；退出界面控件不会停止后台服务。后续重新打开控制器：macOS / Ubuntu 运行 `millionaire control`，Windows 从“开始菜单 → Millionaire Controller”、桌面快捷方式或 `runtime\python.exe -m quantide.cli control` 启动（注意原生安装包不会把 `millionaire` 写入系统 `PATH`，Linux 启停系统服务需要 sudo；详情见[原生安装](docs/native-installation.md)与[运维指南](docs/operations.md)）。

## AI 三工坊与 Agent Skill 闭环

不会写代码可以直接用 Web `/factors/studio`；习惯用 Claude Code、Cursor 或 Copilot 的开发者，也可以挂载仓库内置的官方 Skill（`skills/` 目录，附 `.github/skills/` 镜像），通过同一套确定性 CLI 与 AI 协作：

- **Web 三工坊（零代码）**：在 `/factors/studio` 右侧栏点击 **「＋ 新建会话」**（写因子）、**「＋ 新建数据源会话」**（接自定义 CSV/外部库为规范 Provider）或 **「＋ 新建策略会话」**（写日线/30 分钟策略并通过 S1–S5 策略风洞）。通过后可一键开启每日自动跟踪或加入因子组合做消融回测。
- **Agent Skill + CLI（开发者）**：直接让你的 Coding Agent 遵循 `skills/millionaire-factor-mining/SKILL.md`、`skills/millionaire-provider-authoring/SKILL.md` 与 `skills/millionaire-strategy-authoring/SKILL.md`，调用 `millionaire factor/provider/strategy/backtest ... --json` 完成闭环与机器可验证的指纹报告导出。

完整配置步骤、三类对话的复制即用提示词与高频排雷清单，见 **[AI 辅助上手指南](docs/ai-development.md)**。

## 能力定位对比

下表总结各开源项目的核心定位与当前公开特征，便于快速选型，不构成完整评测或优劣排名：

| 维度 | Millionaire CE | Backtrader | VeighNa | Qlib |
| --- | --- | --- | --- | --- |
| **主要定位** | 面向小白与 AI 的 A 股量化工作台：AI 写插件、三座风洞与持续对照 | 通用 Python 事件驱动回测与交易框架 | 面向国内实盘交易与多市场的事件驱动平台 | AI 量化投研平台，偏重因子/模型流水线 |
| **A 股规则与数据门禁** | 内置 SQEP 数据规范、T+1、涨跌停、周期绑定、缺口门禁与 L1–L3 数据风洞 | 需自行编写数据馈送与规则逻辑 | 成熟国内柜台与行情接口生态 | 侧重研究数据集与实验流，交易运行常需二次集成 |
| **AI 开发与确定性风洞** | 内置 Web AI 三工坊、AST/子进程沙箱、未来扰动风洞与五态指纹失效徽章 | 公开文档以手写 Python 策略与扩展为主 | 4.0 含 `vnpy.alpha` ML 模块；公开文档未列同款自然语言风洞闭环 | 偏重脚本/配置驱动投研流程，无内置 Web 对话工坊与五态徽章 |
| **ML 选股与可解释性** | 内置多周期 LightGBM、因子组合预设、消融回测与单笔决策 **SHAP** | 公开文档未列内置表格 ML 消融与单笔 SHAP 面板 | `vnpy.alpha` 提供 Alpha158 与多种 ML 模型训练，非同款预设消融链路 | `qrun` 提供完备量化实验流水线，非本仓库消融+单笔 SHAP 报告 |
| **回测 / 仿真 / 柜台** | 统一 Broker 接口连接回测、仿真与独立 HTTP 模拟柜台 | 偏回测与券商适配 | 偏实盘网关与交易执行 | 偏研究回测 |
| **实盘前一致性对照** | **Shadow-Run** 双实例：日线收盘后、30 分钟按 8 闭合槽位持续对照净值与持仓 | 无内置双实例影子对照 | 公开文档未列同款逐闭合 bar 影子对照 | 公开文档未列同款逐闭合 bar 影子对照 |

<details>
<summary>查证来源与说明（2026-11-18）</summary>

- 对照仅基于查证日可公开访问的项目 README 与本仓库内置流程，“未提及”不代表生态第三方扩展无法实现；具体能力请以各项目最新文档为准。
- 固定对照提交：Backtrader [`b853d7c`](https://github.com/mementum/backtrader/blob/b853d7c90b6721476eb5a5ea3135224e33db1f14/README.rst)（2023-04-19）；VeighNa [`c6e231c`](https://github.com/vnpy/vnpy/blob/c6e231caf32b7fc97e6459817fff66458cf7e7c4/README.md)（4.0，2026-10-06）；Qlib [`5435523`](https://github.com/microsoft/qlib/blob/54355232463878d2eebb91fe0ee5fa7fa1f5976c/README.md)（v0.9.8，2026-10-08）。

</details>

## 文档导航与社区版（CE）边界

| 你现在要做什么 | 推荐阅读 |
| --- | --- |
| 下载安装包、SHA-256 校验与系统放行 | [原生安装](docs/native-installation.md) · [快速开始](docs/quickstart.md) |
| 初始化向导、免 Token 取数与 30 分钟示例池 | [初始化与数据准备](docs/initialization.md) · [常见排障](docs/troubleshooting.md) |
| 用 Web AI 或外部 Coding Agent 写因子/数据源/策略 | [AI 辅助上手指南](docs/ai-development.md) · [因子风洞](docs/wind-tunnel.md) |
| 运行回测、策略风洞、因子研究与参数优化 | [第一次回测](docs/backtesting.md) · [因子研究](docs/factor-analysis.md) · [参数优化](docs/optimization.md) · [策略风洞](docs/strategy-wind-tunnel.md) · [多周期 ML 策略](docs/multi-interval-strategies.md) |
| 看懂 LightGBM 特征、消融回测与 SHAP 归因 | [因子与 LightGBM](docs/factors-and-ml.md) · [预测解释与收益归因](docs/prediction-explanation.md) |
| 转入仿真、看 Shadow-Run、使用模拟柜台与运维 | [仿真与影子对照](docs/paper-trading.md) · [独立模拟柜台](docs/simulated-counter.md) · [启停与备份恢复](docs/operations.md) |
| 自行接入数据源、实时行情、风控与券商扩展 | [数据集与 Provider](docs/data-providers.md) · [数据风洞](docs/data-wind-tunnel.md) · [行情扩展](docs/quote-extensions.md) · [风控扩展](docs/risk-extensions.md) · [柜台适配](docs/broker-adapters.md) |
| 查看功能清单、离线审计命令与后续规划 | [社区版能力与边界](docs/scope.md) · [版本状态与规划](docs/roadmap.md) · [策略与因子审计](docs/strategy-audit.md) |

### 社区版（CE）能力边界

- **社区版 vs 专业版**：Millionaire 是社区版与专业版的合称，当前仓库为开源 **CE**。CE 不开放真实交易账户与券商实盘下单，也不内置三重障碍、回撤卖出、成本止损等私有风控程序（保留通用风控接口供扩展）；这些能力属于 **millionaire pro** 或由用户宿主自行装配。
- **v0.5 版本说明**：30 分钟策略的 `cheat_on_close`（v0.5 显式禁用，计划 v0.6）、1M 预设选因子与跨周期消融/30m-1M SHAP 均规划至 v0.6；源码内置的 `quantide.audit` 离线审计、SHAP 与收益归因仅提供可复现检验依据，不构成收益保证或任意 Python 安全沙箱。
- **文档与安装包同步**：[在线文档](https://zillionare.github.io/millionaire/)随默认分支发布；若需查看当前开发分支的最新文档，可直接在仓库浏览 [`docs/`](docs/) 或在本地运行 `mkdocs serve`（不依赖第三方字体或脚本）。安装包以 [GitHub Releases](https://github.com/zillionare/millionaire/releases) 实际产物与校验文件为准。

## 源码开发与贡献

源码运行与开发要求 Python 3.13：

```bash
# macOS / Linux
python3.13 scripts/install.py --ml30m
.venv/bin/millionaire --open

# Windows
py -3.13 scripts\install.py --ml30m
.venv\Scripts\millionaire.exe --open
```

完整源码环境配置、开发者验收门禁、代码质量预算与目录规范，请参阅[源码安装](docs/installation.md)、[开发者验收](docs/developer-acceptance.md)、[质量管理](docs/quality.md)和[开发目录约定](docs/project-layout.md)。
