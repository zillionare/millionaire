# Millionaire

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776ab.svg)](pyproject.toml)
[![Platform](https://img.shields.io/badge/Platform-macOS%20ARM64%20%7C%20Ubuntu%20x86__64%20%7C%20Windows%20x64-475569.svg)](docs/native-installation.md)
[![Docs](https://img.shields.io/badge/Docs-Online-0891b2.svg)](https://zillionare.github.io/millionaire/)
[![Releases](https://img.shields.io/github/v/release/zillionare/millionaire?display_name=tag&label=Releases)](https://github.com/zillionare/millionaire/releases)


![Millionaire：三座确定性风洞检验下的量化工作台](docs/assets/hero-wind-tunnel.jpg)

**会说话，就能做量化。门槛低到无，专业不妥协。**

Millionaire 是革命性的开源量化工作台：全球首次把"不懂代码、只会用 AI 对话"的人，也能写出工业级水准因子和策略的愿景变成现实。门槛可以低到会打字就行，但专业底线由三座确定性风洞钉死，一分不让。[在线文档](https://zillionare.github.io/millionaire/) · [下载安装包](https://github.com/zillionare/millionaire/releases)

## 它是怎么把这件事做成的？

先问一个更本质的问题：为什么过去只有配备几十名工程师的专业量化团队，才写得出"工业级"的策略？答案并不复杂——因为策略的全部复杂度，压在了一个人身上。你要同时懂数据清洗、懂特征构造、懂模型训练、懂 A 股的交易规则，还要懂怎么不让自己骗自己（比如回测里不小心用到了未来才知道的数据）。普通人一旦试图从头写一个完整策略，几乎必然在某个环节摔倒。

Millionaire 做的事，说穿了就是把这几个"必然摔倒"的台阶拆掉——拆掉两个最关键的，再用一批小修小补把剩下的垫平。

### 第一步：把"写策略"降级成"写因子"

这是最关键的架构决定。Millionaire 没有让用户去写一整个交易策略——选股逻辑、持仓规则、止损时机全部纠缠在一起。它选定了"多因子机器学习框架"作为策略开发的统一底座：策略骨架是固定的，因子是可插拔的零件。用户要做的，只是决定往这个骨架里塞哪些因子参与训练——换一套因子组合，就是换一个策略。

这套底座选的是梯度提升树（LightGBM 这一类模型），而不是更时髦的深度学习，这个选择有坚实的实证和理论依据。芝加哥大学 Gu、Kelly、Xiu 发表在《金融研究评论》（Review of Financial Studies，2020）的《Empirical Asset Pricing via Machine Learning》系统比较过各类机器学习方法在资产定价问题上的表现；NeurIPS 2023 的一项研究《When Do Neural Nets Outperform Boosted Trees on Tabular Data?》则给出了更具体的解释：梯度提升树在处理有偏分布、长尾分布这类不规整表格数据时明显更稳健——而因子数据正是典型的不规整表格数据，缺失、异常值、分布漂移样样都有。选树模型不是因为它老派，是因为选股因子这个具体问题，恰好是它的主场。

这一步真正带来的，是把"要会写一整个策略"这种综合能力，换成了"要会描述一个因子"——把一整块说不清楚的复杂度，打散成一个个小到可以单独讲清楚、单独测清楚的零件。

### 第二步：让 AI 写因子，但用风洞保证它写对了

"让 AI 写代码"这件事本身并不新鲜，随便一个代码助手都做得到。Millionaire 真正的突破，不在于让 AI 去写因子、接数据源，而在于它在 AI 写完之后，立了几座"风洞"：数据风洞、因子风洞、策略风洞。AI 写出来的因子要不要用、新接的数据源靠不靠谱，不是看它读起来顺不顺，是拉进风洞里实测——有没有偷看未来数据、有没有违反 T+1 和涨跌停规则、数据覆盖率够不够。改一行代码，风洞结论立刻失效，必须重新过一遍，不允许"曾经测过"这种说法滥竽充数。

这两步合在一起，才是"不懂代码的人也能写出工业级策略"这件事真正站得住脚的原因。光让 AI 写代码，没人把关，质量是随机的；光有框架降级，没有 AI 代劳，门槛还是立在那里没人跨得过去。少了任何一个，这件事都成立不了。

### 剩下的，都是在替你把关

在这两件事之上，Millionaire 还做了一批进一步压低门槛、兜住质量的设计：

- **预置好的三周期机器学习策略**（日线、30 分钟、月线），大多数场景不需要从零搭建；
- **仿真与影子对照（Shadow-Run）**——社区版用实时行情跑仿真，历史行情就绪后再独立回放，逐日或逐 30 分钟对照信号与账户。真实交易属于 millionaire pro；
- 以及一整套内置的交易规则与风控叠加——T+1、涨跌停、未来数据检测，A 股特有的坑在框架层面直接堵死，不需要用户自己记得去防。

这些不是锦上添花的功能清单，是同一个逻辑的延伸：凡是能用系统性手段保证正确性的地方，就不该指望用户自己小心。

## 界面一眼看懂

| 跟 AI 聊天做选股指标：自动写代码、过风洞、看历史效果 |       策略回测报告：收益曲线、买卖点与风洞「通过」门禁        |
| :--------------------------------------------------: | :-----------------------------------------------------------: |
|  ![Web AI 三工坊界面](docs/assets/ui-ai-studio.png)  | ![回测报告与策略风洞页面](docs/assets/ui-backtest-report.png) |

| 指标有没有用，看分组柱状图就懂（高分组与低分组的未来收益一目了然） |
| :----------------------------------------------------------------: |
|    ![因子研究详情与追踪图表](docs/assets/ui-factors-report.png)    |

## 3 分钟免 Token 上手

本版面向新安装，不支持从 v0.5 或更早版本直接升级。备份默认不含完整行情，恢复需使用新目标；已有数据请先阅读[日常运维](docs/operations.md)。

1. **下载安装**：前往 [GitHub Releases](https://github.com/zillionare/millionaire/releases) 下载对应系统安装包（支持 macOS Apple Silicon、Windows、Ubuntu）。Windows 是图形安装向导，Ubuntu 用 `apt install` 安装 `.deb`；macOS 可双击 `.pkg` 安装，也可解压自包含的 `.tar.gz` 后运行 `sh install.sh`（未签名安装包的校验与系统放行步骤见[原生安装](docs/native-installation.md#先校验再放行)）。
2. **跟着向导点几下（免 Token 可用）**：浏览器打开 `http://127.0.0.1:8130`，设好你的管理员密码：
   - **历史行情**：没有付费数据接口也能直接用——向导支持**免 Token** 免费联网下载 A 股历史日线与示例 30 分钟线（也可使用自己的 Tushare 账号）。
   - **AI 模型**：支持接入 DeepSeek、通义千问、OpenAI 或本地模型（Ollama 等）；暂时不配也可以直接跳过，不影响回测与研究功能。
3. **跑出你的第一个策略**：在网页点开 **AI工坊** 跟 AI 聊出第一个选股指标，再去 **策略** 页面跑一次回测；转入[仿真](docs/paper-trading.md)还需要满足策略与成交规则，配置 **Tushare 历史源（至少 3000 积分）**取得当日盘前复权因子，并单独选择实时行情源。没有 Tushare 实时权限也可用腾讯演示或自己的行情扩展。

> 安装后系统会自动提供桌面控件（macOS 菜单栏 / Windows 系统托盘 / Ubuntu 桌面窗口），随时启停服务或打开网页；详细说明见[原生安装](docs/native-installation.md)与[日常运维](docs/operations.md)。

## 和常见开源量化工具相比，有什么不同？

下表只总结各项目的核心定位与上手特点，帮你判断适不适合自己，不代表优劣排名：

| 维度               | Millionaire（社区版）                                    | Backtrader                                | VnPy                                       | Qlib                                     |
| ------------------ | -------------------------------------------------------- | ----------------------------------------- | ------------------------------------------ | ---------------------------------------- |
| **更适合谁**       | 想用自然语言上手、专注 A 股研究的个人与 AI 协作用户      | 熟悉 Python、习惯自己写代码做回测的开发者 | 需要对接国内期货/实盘交易网关的专业交易者  | 做大规模量化模型与机器学习实验的研究团队 |
| **上手方式**       | 网页点选 + 中文对话，AI 帮你写指标、接数据、写策略       | 以手写 Python 脚本为主                    | 桌面端与 Python 接口为主，偏重交易执行     | 偏配置文件与实验流水线                   |
| **A 股规则适配**   | 开箱内置 A 股 T+1、涨跌停、复权与缺失数据拦截            | 需自行编写数据馈送与规则逻辑              | 国内市场网关与交易生态成熟                 | 侧重研究数据流，交易运行常需搭配其他组件 |
| **防止回测“掺水”** | 内置确定性风洞，自动拦截偷看未来与违规代码，改动即需重检 | 需开发者自行排查前瞻与撮合问题            | 公开文档未列同款自然语言风洞体检           | 公开文档未列同款网页风洞与自动拦截       |
| **选股透明度**     | 内置多周期智能选股，可查看单次选股各指标贡献（SHAP）     | 无内置同类可视化选股归因                  | 4.0 提供多因子模型模块，非同款单笔归因闭环 | 提供完整量化实验流水线，偏重模型研究     |
| **实盘前对账**     | 内置影子对照（Shadow-Run），仿真与回测同屏对账           | 无内置双实例影子对照                      | 公开文档未列同款逐周期影子对照             | 公开文档未列同款逐周期影子对照           |

<details>
<summary>对照说明与参考来源（2026-11-18）</summary>

- 对照仅基于查证日公开可访问的项目 README 与本仓库内置能力，“未提及”不代表第三方生态无法扩展；具体功能请以各项目最新文档为准。
- 参考版本：Backtrader [`b853d7c`](https://github.com/mementum/backtrader/blob/b853d7c90b6721476eb5a5ea3135224e33db1f14/README.rst)（2023-04-19）；VeighNa [`c6e231c`](https://github.com/vnpy/vnpy/blob/c6e231caf32b7fc97e6459817fff66458cf7e7c4/README.md)（4.0，2026-10-06）；Qlib [`5435523`](https://github.com/microsoft/qlib/blob/54355232463878d2eebb91fe0ee5fa7fa1f5976c/README.md)（v0.9.8，2026-10-08）。

</details>

## 按目标找文档

| 你现在想做什么                           | 直接看这篇                                                                                                                                                          |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 第一次下载、安装并完成初始化             | [快速开始](docs/quickstart.md) · [原生安装](docs/native-installation.md) · [初始化向导](docs/initialization.md)                                                     |
| 用中文让 AI 帮你写指标、接数据、做策略   | [AI 辅助上手指南](docs/ai-development.md)                                                                                                                           |
| 跑第一次回测、看懂体检与选股解释         | [第一次回测](docs/backtesting.md) · [因子研究](docs/factor-analysis.md) · [预测解释与收益归因](docs/prediction-explanation.md)                                      |
| 转入仿真盘、看影子对照与日常维护         | [仿真与影子对照](docs/paper-trading.md) · [日常运维](docs/operations.md) · [常见排障](docs/troubleshooting.md)                                                      |
| 风洞原理与多周期策略进阶                 | [因子风洞](docs/wind-tunnel.md) · [数据风洞](docs/data-wind-tunnel.md) · [策略风洞](docs/strategy-wind-tunnel.md) · [多周期策略](docs/multi-interval-strategies.md) |
| 自己接入数据源、实时行情、风控或券商接口 | [数据源插件](docs/data-providers.md) · [行情扩展](docs/quote-extensions.md) · [风控扩展](docs/risk-extensions.md) · [柜台适配](docs/broker-adapters.md)             |

## 开发者与源码运行

> 包名与命令均为 `millionaire`，Python 导入名为 `quantide`；如果你习惯用 **Claude Code、Cursor、GitHub Copilot** 等外部编程助手，仓库内置了官方 `skills/` 技能文件与命令行闭环，详见[AI 辅助上手指南](docs/ai-development.md#进阶接入外部-coding-agent-与-cli-闭环)。

从源码启动需要 Python 3.13：

```bash
# macOS / Linux
python3.13 scripts/install.py --ml30m
.venv/bin/millionaire --open

# Windows
py -3.13 scripts\install.py --ml30m
.venv\Scripts\millionaire.exe --open
```

更多工程文档见[源码安装](docs/installation.md)、[开发者验收](docs/developer-acceptance.md)、[质量管理](docs/quality.md)和[开发目录约定](docs/project-layout.md)。在线文档随默认分支自动发布，本地也可在源码目录运行 `mkdocs serve` 查看。
