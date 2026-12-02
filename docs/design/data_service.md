# 数据服务实现参考

本页面向扩展开发者。最终用户先阅读[标准行情交换格式](../SQEP.md)、[数据集与 Provider](../data-providers.md)、[数据风洞](../data-wind-tunnel.md)、[初始化](../initialization.md)和[行情扩展](../quote-extensions.md)。

## 当前职责

- 规范数据集层（`quantide/data/datasets/`）：以 `ProviderPlugin` 与 `DatasetCapability` 定义 6 核心 + 2 可选规范数据集（`NULL` + `*_status` 缺失枚举），通过 `provider_runner.py` / `process_runner.py` 在隔离子进程与严格模块白名单静态扫描下执行（JSON + parent-assigned `O_NOFOLLOW` / 64 MiB / `memory_map=False` sidecar 回传），`registry.json` 结构损坏时 fail-closed 报错而不静默回退。
- 存储与就绪门禁：`provider sync` 当前将四项辅助数据集写入 `data/aux/<dataset>`；本地覆盖按逐 `(market × trading_day)` 校验完整性并对 `bars` / `aux` / `security_history` / `calendar` / `security_list` 的损坏分区报告 `corrupt_partition`；D-42 在启用/向导/风洞时持久化并汇报 30m/日线一致性（`consistency_report.json`）。
- 抓取端口将内置供应商响应转换为规范数据，声明数据集、市场和周期能力。
- 同步任务集中编排数据下载、覆盖校验和落盘，记录持久化阶段/错误与中断状态。
- 日线/分钟存储与行情 Hub 向策略提供对应数据视图，形成中 bar 与历史闭合 bar 有区别。
- Paper 撮合、策略、风控扩展和页面复用行情 Hub；其中实时行情扩展在服务进程内接入，而历史 Dataset Provider 在隔离子进程运行。
- 本地数据写入和分区索引使用原子路径及锁；下载失败不能伪装为已覆盖。

## 扩展检查

新增源先验证 schema、证券编码、交易所时间、复权、成交量/金额单位、空值和失败传播。供应商能力不是全局“可用/不可用”开关，不能用一个接口成功推断所有历史或市场可用。真实源回归与离线替身分别保留证据，见[质量门禁](../quality.md)。

## 历史设计的处理

此前长篇数据服务草案混合了历史问题、目标设计和旧启动方式，现已移出用户手册，保存在仓库 `.louke/project/reviews/2026-11-02/DATA-SERVICE-HISTORY.md`，仅供追溯。其中的旧环境变量启动指令和“尚未修复”状态不能作为当前操作指南。腾讯仅按默认关闭、一次固定 30 天的演示合同运行，不能沿用旧文档无限续开。
