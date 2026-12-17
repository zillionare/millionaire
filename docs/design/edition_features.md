# 版本功能边界

Millionaire 社区版（CE）的分发包名和运行时版本标识均为 `millionaire`。Millionaire 产品家族还包括独立维护的 `millionaire pro`；专业版能力在产品文档中会明确标注。共享适配边界可供 pro 使用；专业版不在本包内，可通过版本门禁启用真实交易。

## CE 行为

- **实盘不可用**：实盘顶部/侧栏入口、实盘账户组件、实盘页面、gateway 设置页和实盘部署控制不出现在 CE 界面中。
- **直接请求被拒绝**：对实盘路由、实盘部署端点、实盘账户端点和 gateway 设置的直接请求返回 HTTP 503，并给出明确的 CE 不可用响应；即使旧配置数据库中保留了 gateway 或 QMT 设置也一样。
- **初始化边界**：CE 保留共享的向导状态机，但把 gateway 设置步骤替换为实时行情数据源配置（Tushare `rt_k` 自动选用 / 一次 30 天腾讯演示 / 自定义扩展引导 / 暂不启用）。提交 gateway 字段不能在 CE 中启用实盘 gateway。
- **仿真保留**：初始化和仿真/纸面账户、策略运行时仍可用。行情继续来自 `MarketDataHub`，包括 Tushare 官方 `rt_k` 实时快照、用户显式启用的行情扩展或一次固定 30 天的腾讯演示。腾讯默认关闭，覆盖全部 A 股和主要指数，约每 30 秒刷新一轮，仅交易时段运行，到期后不能续期。
- **旧实盘运行时不恢复**：持久化的 `live` 运行模式不会恢复；相关策略运行时标记为 `status=blocked`、`block_scope=edition`，gateway broker 不会启动。通用 gateway 和实盘适配模块保留为适配边界，但 CE 不暴露也不注册它们。
- **风险程序注册表为空与开放扩展边界**：内置默认风险程序注册表为空，CE 不内置三重障碍、回撤卖出、成本止损或 `hold_buffer`/`buffer_k`/`pe_ttm`/`pb`/`turnover_rate`/`industry_neutralize` 等专有控制；宿主可显式注册自定义 `RiskProgramAdapter`，用户也可通过 `millionaire risk-extension enable`（`extensions/risk_extensions.py`）启用自定义扩展（见[用户风控扩展](../risk-extensions.md)），通用 `RISK_OVERLAY` 声明只通过该注册表解析。外部因子插件与用户策略目录同样保持开放。
- **部署调用失败**：直接调用 `deploy_to_live` 会在解析回测或接触 gateway broker 之前抛出 `FeatureUnavailableError("CE edition 暂不支持实盘交易")`。

版本门禁实现在 `quantide.config.features`。应用和运行时边界应使用 `supports_live_trading()` 或 `require_live_trading()`，不要删除共享 gateway 内部实现。

## 专业版合同测试

gateway 适配器和私有实盘运行时内部实现仍可在共享源码树中测试，但这些测试必须显式启用开发版本覆盖。现有内部版本标识和测试标记是兼容契约，保留当前拼写：

```bash
QUANTIDE_ENABLE_EDITION_OVERRIDE=1 \
QUANTIDE_EDITION=zillionaire \
pytest tests/e2e -m private_only
```

普通 CE 测试排除 `private_only` 标记。CE 测试必须断言不可用异常或版本阻断，不能断言实盘 broker 已启动。
