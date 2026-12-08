# 常见问题与故障处理

先确认安装版本、平台架构和服务状态，再查看具体任务/策略错误。保留报错时间、报告或任务 ID、脱敏参数与相关日志片段，避免用重新初始化或删库掩盖问题。

| 现象 | 检查与处理 |
| --- | --- |
| 找不到 `millionaire` | macOS 默认命令在 `~/.local/bin`，可先用完整路径；Ubuntu 检查包安装结果；Windows 用控制器快捷方式或[安装 Python 路径](operations.md) |
| 浏览器打不开 | 确认服务运行、地址/端口正确、没有第二实例占用；服务器远程访问优先使用[SSH 隧道](native-installation.md) |
| 一直显示初始化 | 完成 wizard 的管理员密码和数据下载步骤；检查服务账户的目录权限与任务错误 |
| `admin` 无法登录 | 系统没有默认密码；使用 wizard 中设置的密码，确认浏览器访问的是同一个服务/配置目录 |
| token 正确但下载失败 | 核对具体接口权限、限频、日期和网络；保存错误中的接口名，不要只反复替换 token |
| 下载进度停住 | 查当前任务状态和错误，区分仍在等待、冷却、失败和 interrupted；修正原因后从对应维护页重试 |
| 日线有数据但 30 分钟/就绪检查失败 | 覆盖度按策略 `REQUIRED_DATASETS` 的逐 `(market × trading_day)` 核验，也会报告 `corrupt_partition` 坏分区；检查分钟目录覆盖、市场后缀与起点，北交所分钟需通过[数据集 Provider](data-providers.md) 扩展 |
| 数据源页或 CLI 报 `ProviderRegistryError` | `<config_dir>/providers/registry.json` 损坏或结构非法时不再静默回退内置源；按页面或 CLI 自救提示检查、修复或备份重置 `registry.json` 后重试 |
| 出现黄色 `30m 与日线一致性 WARN` | 非阻塞提示（不影响回测、风洞与仿真放行），说明本地 30m 聚合与日线在价格、量额（>2%）或停牌标注上存在差异，可在数据风洞或样本核对时排查 |
| 扫描不到新策略 | 在向导第 2 步或“系统设置 → 工作目录”配置源码树外的持久“用户策略目录”，确认服务账户可读；查看语法/导入诊断，类需继承正确基类；修改后重启并重扫 |
| 提示周期冲突或 30m `cheat_on_close` 报错 | 按策略声明运行（不支持 `1m`），日线不能临时改为 30 分钟；v0.5 显式禁止 30 分钟使用 `cheat_on_close`（请改用 `fill_mode="next_open"`） |
| 回测没有成交、预热被拒或报错 `ValueError` | 检查是否命中停牌拒绝撮合（`TradingHaltedError`）、历史预热条数不足（含 0 条均显式拒绝）、费用/滑点冲突别名（`stamp_duty`/`stamp_tax` 或 `slippage`/`slippage_pct` 数值不等会报错）、信号与可用资金/整手/T+1/涨跌停；合法无信号不会通过仿真门禁（`INCONCLUSIVE`） |
| 升级后同参数回测收益变化 | v0.5 默认滑点为 `0.001`（复现零滑点历史配置需显式传 `slippage: 0.0`），且 `stamp_tax` 已统一折算入 `stamp_duty` 计费 |
| 回测结束日变短 | 对照本地日线覆盖和报告实际区间，先补数据再重跑 |
| LightGBM 无法导入 | 原生包核对安装完整性；源码安装启用 `ml30m` extra，macOS 源码运行还需先安装 OpenMP（`brew install libomp`），见[源码安装](installation.md) |
| “买入归因”为空 | 只支持声明 `ATTRIBUTION = "shap"` 的策略（当前为 `LightGBM1DStrategy`）；数据/模型上下文不足或证券不在截面也可能没有结果 |
| 优化没有最优结果 | 检查候选错误、有效交易数和指标；报错组合自动从排序排除，全部报错则任务标 `failed`；先用小网格 |
| 仿真运行但不下单或“转仿真运行”被禁用 | 部署放行看实现资格与合法性：官方内置且只用内置因子按发布认证直接放行；用户策略或叠加外部自定义因子需一次结构身份匹配的策略风洞 `PASS`。成交模型须与仿真对齐（显式 `next_open`）；运行时检查时段、周期、行情新鲜度与风险事件 |
| 腾讯演示已到期 | 期限不能续开；接入用户行情扩展，配置并重启服务 |
| 扩展启用失败 | 用 `millionaire quote-provider status`（与 `risk-extension`、`provider` 区分）定位路径，检查工厂函数与 `start/stop`；失败不会自动换源 |
| 关闭控制器后仍运行 | 这是预期行为；要停止后台工作需在控制器中停止服务 |
| 重启/升级后仿真策略变成 `blocked` 或状态不明 | v0.5 重启会复核持久化 `gate_fingerprint` 与 `PASS` 报告；升级版本、改动源码/配置/因子或缺少指纹的旧规格都会标为 `blocked` 并记风险事件而不自动恢复，需重检策略风洞拿到 `PASS` 后重新部署；活动委托与处理中 intent 先对账，不手工重发 |
| CE 没有实盘/三重障碍 | 本版范围如此，不通过改旧配置启用；账户收益归因与离线审计见[解释与归因](prediction-explanation.md)和[审计](strategy-audit.md) |

## 反馈问题

在 [GitHub Issues](https://github.com/zillionare/millionaire/issues) 提供：版本、操作系统与架构、原生/源码安装方式、最小复现步骤、期望/实际结果、任务/报告 ID 和脱敏日志。不要上传 token、管理员密码、完整认证数据库或真实账户凭据。日志和备份位置见[运维](operations.md)。
