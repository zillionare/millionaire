# 标准行情交换协议（SQEP）

SQEP 是本项目统一行情数据约定的名称，涵盖字段、证券编码、时间、单位与适配边界。现有实现通过抓取端口、标准 schema、历史存储和行情 Hub 提供这套约定，接入时按下述接口实现。

策略使用框架标准数据，供应商的字段名、证券编码和单位由 adapter 转换。统一格式使策略可以复用，但不能让没有权限或没有覆盖的数据自动出现。

## 当前数据源

| 数据 | 内置/扩展来源 | 范围与前提 |
| --- | --- | --- |
| 证券列表、交易日历、日线及辅助字段 | Tushare / BaoStock（内置）及自定义 [Dataset Provider](data-providers.md) | Tushare 覆盖沪深北（依赖账号权限）；BaoStock 免 token 覆盖沪深 `calendar`/`security_list`/`bars:1d`/`st_status`/`adj_factor`（不含 `limit_price`/`daily_basic`/指数）；自定义 Provider 经数据风洞后支持 3 项核心（`calendar`/`security_list`/`bars:1d`）与可选 `bars:30m`（旧辅助数据集兼容可选） |
| 30 分钟历史 | BaoStock 分钟路径 / 自定义 `bars:30m` Provider | 沪深历史回补起点为 2020-01-02；北交所分钟线需通过自定义 Dataset Provider 扩展 |
| 盘中实时行情 | Tushare `rt_k`、用户扩展或可选腾讯演示 | 实时源提供证券、时间戳、最新价、累计成交量和累计成交额，OHLC 与昨收可选；当日涨跌停价由开盘前独立历史任务获取。腾讯默认关闭，一次 30 天，覆盖全部 A 股和主要指数，约每 30 秒刷新一轮，仅交易时段运行 |

抓取适配层可以处理更多分钟粒度，但策略正式运行合同支持日线（`1d`）、30 分钟（`30m`）和月线（`1M`，由日线按交易日历闭合交易月聚合）。显式请求不支持的市场会失败，不能静默改周期或把缺口当停牌。

## 规范数据集与缺失语义

| 字段 | 含义 |
| --- | --- |
| `asset` | 证券代码，如 `000001.SZ`、`600519.SH`；指数接口也有 `index_code` |
| `date` | 日线的交易日；规范 `bars:30m` 为 `Asia/Shanghai` 时区收盘时刻（`pl.Datetime("us", "Asia/Shanghai")`），策略视图按接口使用 `frame`/`dt` 时间列 |
| `calendar` 附加字段 | 含 `close_time` 与 `is_early_close`，支撑交易日历驱动收盘/提前收盘时刻 |
| `open/high/low/close` | 价格，元；是否复权取决于获取接口的明确参数 |
| `volume` | 成交量，手；一手为 100 股，委托数量通常使用股 |
| `amount` | 成交额，千元；不要直接当作元与账户现金相加 |
| `adjust` | 累计复权因子 |
| `is_st` | ST 标记 |
| `up_limit/down_limit` | 当日涨跌停价；必须保留缺失含义，不能自行统一推算为 10% |
| `*_status`（含 `price_status`） | 缺失状态枚举：`ok` / `suspended` / `no_permission` / `unpublished` / `not_applicable`；缺失值写 `NULL` 而不伪造为 `0`/`1.0`/`False`，`price_status == "suspended"` 或 `volume <= 0` 在回测撮合会被拒单 |

v0.5 规范数据集体系（3 项核心：`calendar`、`security_list`、`bars:1d`；可选：`bars:30m`；`st_status`、`limit_price`、`adj_factor`、`security_history` 保留为兼容可选数据集）完整字段与校验规则见[数据集与 Provider](data-providers.md)与[数据风洞](data-wind-tunnel.md)。

Tushare 日线（`daily`）的 `vol`（手）与 `amount`（千元）为规范口径；Tushare `rt_k`、BaoStock 的股/元以及腾讯实时快照的万元成交额（`* 10`）均在适配路径中转换为手/千元（注意腾讯科创板 `688`/`689` 源成交量口径为股）。直接调用原供应商适配器时仍须确认其原始口径。日线附带的 ST、限价和复权因子不是每个原始分钟响应都自带，按对应存储/视图补充，不能只检查 OHLC 列存在就认为执行所需数据齐全。

## 时间与形成中的 bar

策略使用交易所时间，A 股按 `Asia/Shanghai` 理解。30 分钟的 `10:00` bar 表示 `09:30–10:00` 这一段；午休、节假日和下一交易日应使用交易日历，不能加固定自然时间。

历史接口可通过 `include_forming_bar` 明确是否包含正在形成的 bar。盘中当前 bar 的 high/low/close 会变化；若策略需要已完成 bar，应显式关闭形成中 bar。“记录属于某个交易日”也不意味着该记录在当日开盘就已可得。

## 复权

历史日线和 30 分钟线在复权视图中把 `up_limit`、`down_limit` 和 OHLC 乘以同一系数，只调整一次。前复权系数为该行因子 / 该证券基准日因子，成交量反向折算、成交额不变；`adjust=None` 返回原价。盘中历史以当日已确认因子换基准，不需要伪造今日收盘线。**当日交易所价格带、委托撮合与持仓估值使用当日原价，不再复权。**

区分原始价格、前复权、后复权与真实账户成交价。内置 ML 因子计算接收原始日线，在因子层按“原始价 × 累计复权因子”处理；不要先前复权后再重复乘因子。策略历史查询的默认调整方式应以调用接口为准；成交和账户不能用复权价格替代真实价格。

## 完整性和失败

下载任务会检查覆盖、缺失 session 和内部分钟缺口。完整 bar 或明确停牌证据才能关闭相应缺口；不凭空补零价或造平盘。源错误、限频和存储失败应在任务中报告。BaoStock 请求有共享会话和持久化冷却，遇到冻结/限频不应反复重启以绕过。

日线完整性以配置的 `epoch` 为边界。维护任务先补尾部，再按最近月份向历史回补；每轮有本地窗口预算。回测/策略检查启动前会按策略 `REQUIRED_DATASETS` 执行逐 `(market × trading_day)` 数据就绪预检。全市场回测只在证券列表有完整上市日期时，才从该市场首只证券上市日起要求该市场连续覆盖；不会按已下载的第一根 K 线缩短校验窗口。预检发现的问题按严重性处理（`corrupt_partition` 坏分区及关键数据缺口会阻断运行，`daily_basic` 和基准指数等可选数据按场景记录警告）。此外 30m 与日线一致性检查（`consistency.py`）在启用或向导同步后给出非阻塞 `WARN` 提示。无法补全的区间保存到本地缺口库并同步到风险事件，重叠区间会被预检拒绝。

添加历史数据源请使用 v0.5 **Dataset Provider** 插件契约：实现 `PROVIDER_PLUGIN = ProviderPlugin(...)` 声明 `DatasetCapability`，并通过[数据风洞](data-wind-tunnel.md)与隔离命令行闭环（`millionaire provider init/check/register/enable/sync`）接入，详见[数据集与 Provider](data-providers.md)（`HistoricalDataFetcherPort` / `DataFetcherRegistry` 仅作为内置抓取适配器内部接口保留）；实时源按[行情扩展](quote-extensions.md)接入。历史源应明确区分额度/限频、权限、参数错误和空数据，并先验证证券编码、日期、单位、复权、错误传播和缺失状态再投入策略使用。
