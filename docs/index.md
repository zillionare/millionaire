# Millionaire 用户手册

> **会说话，就能做量化。**
> AI 帮你写因子、接数据、做策略，确定性风洞守住回测底线。

Millionaire 共有两个版本：开源社区版（CE，即你现在看到的版本，包名与命令均为 `millionaire`，Python 导入名为 `quantide`）和专业版（**Millionaire pro**）。CE 提供完整研究底座、回测、进程内仿真与独立 HTTP 模拟柜台；真实交易与内置三重障碍等私有风控程序属于 **Millionaire pro** 或用户宿主扩展。

![Millionaire 四大差异化支柱](assets/four-pillars.svg)

## 四大差异化支柱

1. **AI 因子工坊 + 确定性风洞**：Web `/factors/studio` 默认打开 AI 因子工坊（同页支持切换数据源 Provider 与策略工坊）生成单文件插件，风洞按指纹检查未来数据扰动、跨证券隔离、确定性、预热契约与人工样本；源码、配置或数据指纹变化后徽章降级为 `STALE`。详见[AI 辅助上手指南](ai-development.md)、[因子风洞机制](wind-tunnel.md)、[数据风洞](data-wind-tunnel.md)与[策略风洞](strategy-wind-tunnel.md)。
2. **因子组合裂变 LightGBM + 单笔 SHAP**：内置日线 `LightGBM1DStrategy`、30 分钟 `LightGBM30mStrategy` 与月线 `LightGBM1MStrategy`；日线与 30 分钟支持保存因子组合（1M 预设延至 v0.6），日线并提供消融回测与单次决策的 SHAP 归因（30m/1M 消融与 SHAP 规划至 v0.6）。
3. **三模式一致与开放柜台**：回测、仿真和独立 HTTP 模拟柜台复用统一 Broker 接口；用户可按契约适配自己的柜台，并用模拟柜台验证。
4. **日线 / 30 分钟 Shadow-Run**：进入仿真前须以本地行情通过策略风洞（`PASS`）并使用显式 `next_open` 成交口径；仿真实例按当前行情运行，影子实例按策略周期独立回放；30 分钟使用 8 个闭合槽位（10:00、10:30、11:00、11:30、13:30、14:00、14:30、15:00），forming bar 不会触发回放；记录缺口、T+1、真实 actual 事实和重启恢复，在对照页展示净值、回撤、持仓与逐 bar 明细。

## 3 分钟免 Token 起步

安装并启动后，向导先在第 4 步提供可跳过的 AI 助手配置；第 5 步以 Tushare 为标准历史数据源，没有 Tushare token 或积分时可在该步选择 BaoStock 免 Token 沪深历史日线，并选择 30 分钟线下载档位（默认 `example_pool` 在核心日线初始化后自动补充 30 只示例标的近 1 年 30 分钟线并做 30m/日线一致性检查，也可选择全部沪深后台任务或暂不下载）。第 6 步在具备 Tushare `rt_k` 权限时自动选用，否则可选暂不启用或腾讯 30 天演示（自定义扩展在向导外通过 `millionaire quote-provider enable` 启用）；跳过 AI 助手配置仍可使用回测、因子研究和审计功能。

## 核心能力

**策略在回测、仿真和实盘间无感切换** Millionaire 把交易和撮合从策略逻辑中剥离出来，使用统一的 Broker 接口，再通过适配器提供不同运行模式下的交易、撮合实现。遵循框架接口的策略沿用同一份交易逻辑，切换模式时无需改写策略代码。社区版已提供回测、进程内仿真和[独立模拟柜台服务](simulated-counter.md)，可在无券商环境下完整演练跨进程 HTTP 委托、撮合与重启对账；真实交易由 **Millionaire pro** 或用户宿主扩展接入。

**不锁定券商** 实盘接口的门槛和接入标准始终在变。Millionaire 提供统一的 HTTP 交易接口，将柜台与策略进程分开，你可以根据券商实际开放的接口自行适配柜台；即使不熟悉编程，也可让 AI 依据接口、参考实现和验收用例协助完成。社区版提供适配边界和模拟柜台，真实账户接入由 **Millionaire pro** 或用户宿主扩展装配。详见[柜台适配指南](broker-adapters.md)。

**不锁定数据源** 适配器将供应商数据转换为统一字段、时间和单位：历史数据进入标准存储，实时行情进入行情 Hub。项目内的这套数据约定称为 SQEP（标准行情交换协议）；在此之上，v0.5 提供独立的 Dataset Provider 插件与 L1/L2/L3 数据风洞验证链路，AI 也可以依据接口和样例协助完成。详见[标准行情交换协议](SQEP.md)、[数据集与 Provider](data-providers.md)与[数据风洞](data-wind-tunnel.md)。

**可靠的数据底座与缺口门禁** 历史数据采集偶有中断或缺失时，框架支持断点续传并优先补齐近期数据。每次回测启动前会自动核对目标区间的数据覆盖度：一旦发现关键行情缺失就明确拦截并提示，绝不在残缺数据上静默跑出失真的净值曲线。

**策略防呆和防作弊** AI 生成或人工编写策略时，最容易混入未来函数、违反交易规则或错配运行周期（例如把按日线设计的逻辑误放到分钟级运行）。框架从底层统一接管成交时序、T+1、涨跌停、资金校验与运行周期绑定，从机制上拦截违例操作与隐性作弊，避免“回测很美、一上实盘就走样”。（涨跌停检查依赖有效的限价数据。）详见[成交时序与策略防呆](execution.md)。

**完备的投研与决策归因闭环** Millionaire 打通了因子检验、模型训练、选股调仓、参数优化、风控叠加、离线审计与归因分析的完整投研链路，并内置基于 LightGBM 的多因子机器学习参考流程。除了常规的账户收益归因，框架还提供一般量化框架少见的 **SHAP 预测解释（决策归因）**，让黑盒模型每一次选股和调仓都能追查到具体的因子贡献。详见[因子研究](factor-analysis.md)、[因子与 LightGBM](factors-and-ml.md)、[策略与因子审计](strategy-audit.md)与[预测解释与收益归因](prediction-explanation.md)。

**主策略与风控策略独立设计** 风控程序只需创建一次，就可以与多个主策略叠加。Millionaire 提供风险程序注册、兼容性检查、优先级及回测/仿真生命周期；用户注册适配器后，即可选择自己的风控程序。**Millionaire pro** 内置多个风控程序，包括基于三重障碍法的止盈止损风控。详见[风险扩展契约](design/risk_program_selection.md)与[用户风控扩展](risk-extensions.md)。

**尾盘竞价模式** 对日线策略，Millionaire 支持 Cheat-on-Close 模型：回测按当日收盘模型撮合，仿真在收盘前依据当时可见行情计算并提交委托。模型前提见[成交时序](execution.md)。

**对照运行（Shadow-Run）** 策略投入持续运行时，Millionaire 自动开启双实例对照运行模式：一边按实时行情推进交易（社区版为仿真盘，**Millionaire pro** 支持实盘），另一边用同一策略和配置按回测方式在每个周期完结、历史行情就绪后独立回放。通过对照两个账户的净值、回撤与每日差额，可以更清晰地分辨策略表现偏离究竟源于“盘中执行与回测假设之间的 gap”，还是市场风格发生了转换。使用入口见[仿真与影子对照](paper-trading.md#shadow-run)。

## 推荐阅读顺序

| 你现在要做什么    | 入口                                                                                                           |
| ----------------- | -------------------------------------------------------------------------------------------------------------- |
| 第一次使用        | [快速开始](quickstart.md) → [安装](native-installation.md) → [初始化](initialization.md)                       |
| 用 AI 写因子/数据源/策略 | [AI 辅助上手指南](ai-development.md)（1 分钟配好模型 + 3 条手把手路径 + 提示词模板）                     |
| 验证策略想法      | [第一次回测](backtesting.md) → [成交时序和防呆](execution.md)                                                  |
| 开发策略或因子    | [编写策略](strategies.md) → [多周期机器学习策略](multi-interval-strategies.md) → [策略风洞](strategy-wind-tunnel.md) → [因子与 LightGBM](factors-and-ml.md) → [因子风洞机制](wind-tunnel.md) |
| 研究和比较结果    | [因子研究](factor-analysis.md) → [参数优化](optimization.md) → [预测解释与收益归因](prediction-explanation.md) |
| 连续运行          | [仿真](paper-trading.md) → [启停、升级与恢复](operations.md)                                                   |
| 自行接入数据/柜台 | [数据集与 Provider](data-providers.md) → [数据风洞](data-wind-tunnel.md) → [行情扩展](quote-extensions.md) → [柜台适配](broker-adapters.md) |
| 核对证据与质量    | [因子风洞机制](wind-tunnel.md) → [策略风洞](strategy-wind-tunnel.md) → [策略与因子审计](strategy-audit.md) → [质量门禁](quality.md) |
| 遇到问题          | [常见问题](troubleshooting.md)                                                                                 |

## 阅读前确认

Millionaire 支持 macOS Apple Silicon（ARM64）、Ubuntu x86_64 和 Windows x64；原生包自带 Python 与固定版本依赖。是否已经发布对应安装包，以 [GitHub Releases](https://github.com/zillionare/millionaire/releases) 的实际文件为准。

Millionaire 社区版已经为实盘做好架构与验证准备，但不内置真实交易下单通道；真实账户接入需通过 **Millionaire pro** 或自行适配柜台扩展完成。

Millionaire 不在分发包中附带真实历史行情，但内置 Tushare 与 BaoStock 接口；BaoStock 日线无需 token。

Millionaire 的仿真交易功能需要实时行情数据。为便于体验，系统内置了基于腾讯财经的临时演示源（默认关闭，可启用一次，30 天后自动到期关闭）；到期后请接入自己的实时行情扩展。更多信息见[版本状态与后续方向](roadmap.md)和[本版能力与版本状态](scope.md)。
