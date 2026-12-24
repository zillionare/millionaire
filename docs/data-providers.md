# 数据集与 Provider

Millionaire 不内置也不分发真实行情数据。它提供统一的标准数据集契约：5 个必需数据集（`calendar`、`security_list`、`bars:1d`、`adj_factor`、`limit_price`）加 2 个可选数据集（`bars:30m`、`st_status`），由你（或借助 AI）用 Provider 把外部数据源接进来。

## 标准数据集与七接口契约

| 数据集 ID | 必需方法 | 准入 | 输出 |
| --- | --- | --- | --- |
| `calendar` | `read_calendar` | 必需 | 交易日历（`exchange` 用 `SSE/SZSE/BSE`） |
| `security_list` | `read_security_list` | 必需 | PIT 证券主数据（`exchange` 用 `SH/SZ/BJ`） |
| `bars:1d` | `read_bars_1d` | 必需 | 纯 OHLCVA 日线（原始未复权价） |
| `adj_factor` | `read_adj_factor` | 必需 | 独立按日累计乘性复权因子 |
| `limit_price` | `read_limit_price` | 必需 | 独立权威涨跌停价 |
| `bars:30m` | `read_bars_30m` | 可选 | 30 分钟纯 OHLCVA（上海时区闭合槽位） |
| `st_status` | `read_st_status` | 可选 | 独立 PIT 历史 ST 状态 |

Provider 必须实现全部 7 个分数据集方法；缺任一方法会被拒绝加载（`invalid_provider_interface`）。5 个必需数据集任一未声明或列入 `unavailable_reasons` 都会拒绝接入（当前不允许部分接入）。两个可选数据集的方法仍须实现：数据源能提供就声明并交付真实数据过风洞；确认不提供或无权限时返回标准空表并在 `unavailable_reasons` 写明原因。可选数据集既未声明能力也未列入 `unavailable_reasons` 会被判定元数据非法。

`bars:1d` 只返回纯 OHLCVA：`date`、`asset`、`open`、`high`、`low`、`close`、`volume`、`amount`，不含 `adjust`/`up_limit`/`down_limit`/`is_st`；平台层在同步写入 `data/bars/daily` 时按 `(date, asset)` 一次性合表为固定 12 列宽表（OHLCVA + `adjust` + `is_st` + `up_limit` + `down_limit`），缺必需值或非正复权因子时拒绝写入，绝不用 `1.0` 补缺。`bars:30m` 落盘 `data/bars/minute30`（固定 8 列）；`st_status`/`limit_price`/`adj_factor` 落盘 `data/aux/<dataset>`。`security_history` 保留 schema 供内置校验，不属于 7 个准入接口。

## 单位与缺失语义

- 价格：元，原始未复权价；不做舍入。
- 成交量：手（1 手 = 100 股）。
- 成交额：千元。
- 未知值一律写 `NULL`；禁止用 `0`、`1.0`、`False` 表示“未知”。
- `adjust` 是按日累计的**乘性**复权因子（单次事件因子需先累计展开）；未知不得用 `1.0` 填充。风洞在 13 只样本股上校验 `r(t) = f_new(t)/f_old(t)` 的乘性连续性（`max |r(t)/k - 1| <= 1e-4`）；跨源切换只对仍在市资产取最后重叠交易日 `t_a`，仅调用 `read_adj_factor` 计算 `k_a = f_new(t_a)/f_old(t_a)` 并改写旧 `adjust`，跳过已退市资产。
- 30 分钟 bar 的 `date` 是**收盘时刻**（`10:00` 表示 09:30–10:00），带 `Asia/Shanghai` 时区。

完整契约见 [SQEP](SQEP.md) 以及代码定义 `quantide/data/datasets/schema.py` 与 `quantide/data/datasets/ports.py`（仓内设计文档位于 `.louke/project/specs/v0.6-006-provider-interface-contract/spec.md`）。

## 凭据配置

Provider 只在 `ProviderPlugin(env_requirements=(...))` 中声明环境变量名，代码从 `os.environ` 读取。系统在管理员的 **系统维护 → 数据源 → 自定义数据源凭证**（`/system/datasource/#provider-secrets`）集中保存任意自定义数据源凭证（文件 `provider_secrets.json`，权限 `0600`、掩码显示、无明文回显或日志）。子进程只注入该 Provider 在 `env_requirements` 中声明的变量（最小权限）；AI 工坊遇到 `missing_env` 会直接给出带 `?secret_names=...#provider-secrets` 的设置链接并进入“待配置凭证”状态，不消耗自动修复轮次。旧的 `TUSHARE_TOKEN` 设置项仍向后兼容读取。

## Provider 目录

Provider 是 `provider_dir`（默认 `<app_config_dir>/providers/`）下的单层 `.py` 文件，文件名等于 `provider_id`。每个文件导出 `PROVIDER_PLUGIN`：

```python
from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    ProviderPlugin,
)
from quantide.data.datasets.schema import empty_frame


class MySource:
    def read_calendar(self, request: DatasetRequest):
        return empty_frame("calendar")

    def read_security_list(self, request: DatasetRequest):
        return empty_frame("security_list")

    def read_bars_1d(self, request: DatasetRequest):
        return empty_frame("bars:1d")

    def read_adj_factor(self, request: DatasetRequest):
        return empty_frame("adj_factor")

    def read_limit_price(self, request: DatasetRequest):
        return empty_frame("limit_price")

    def read_bars_30m(self, request: DatasetRequest):
        return empty_frame("bars:30m")

    def read_st_status(self, request: DatasetRequest):
        return empty_frame("st_status")


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="my_source",
    display_name="我的数据源",
    version="1.0.0",
    env_requirements=("MY_SOURCE_API_KEY",),
    capabilities=(
        DatasetCapability(dataset="calendar", markets=("SH", "SZ")),
        DatasetCapability(dataset="security_list", markets=("SH", "SZ")),
        DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d"),
        DatasetCapability(dataset="adj_factor", markets=("SH", "SZ")),
        DatasetCapability(dataset="limit_price", markets=("SH", "SZ")),
    ),
    unavailable_reasons={
        "bars:30m": "数据源不提供 30 分钟线",
        "st_status": "数据源不提供 PIT 历史 ST 状态",
    },
    provider=MySource(),
)
```

框架把 7 个方法按数据集路由为独立小端口，未声明的（数据集, 市场, 周期）在进入你的代码前就被拒绝。5 个必需数据集齐全才会加载；只声明部分必需数据集或缺少任一方法会被拒绝并说明原因。

### 执行隔离与已知限制

Provider 的所有生产入口（Web 列表/启用、CLI `list/check/register/sync`、AI 工坊工具、覆盖率/复权预检）都在受控子进程里执行你的代码，子进程有超时与内存预算，工作目录切到临时目录。凭据仅按 `env_requirements` 最小权限注入；因子与策略子进程不再接触任何数据源凭证。静态扫描会在比较之前对 `quantide.*` 导入执行**严格白名单**（`SCAN_VERSION = "1.2.0"`，随 `CHECKER_VERSION = "1.1.0+scan-1.2.0"` 进入指纹，规则收紧后旧 `PASS` 会降级为 `STALE`），拒绝以下源码并判 `FAIL`：引用样本集路径的字面量、超过 50 项的单个字面量、相对导入、导入白名单（`quantide.data.datasets.ports` / `quantide.data.datasets.schema` / `quantide.data.datasets.errors`）之外的任何 `quantide` 或 `quantide.*` 模块（含通过包属性访问内部子模块）、访问 `sys.modules`/`sys.__dict__`/`getattr(sys, ...)`/`vars(sys)`、访问 `__builtins__`/`__globals__`/`__subclasses__` 等受禁属性（含 `getattr(..., ...)` 绕过）、导入 `importlib`/`builtins`/`_imp`/`runpy`（含任意子模块与别名），以及 `__import__`/`exec`/`eval`/`compile` 等动态执行入口。子进程结果以 JSON 回传（`pl.DataFrame` 走 IPC 旁文件）；旁文件路径由父进程预先分配并校验（含 `O_NOFOLLOW` 常规文件校验、64 MiB 大小上限，以及 `memory_map=False` 内存解码），父进程不再反序列化任意对象。

## 命令

```bash
millionaire sample install --json                                  # 安装验收样本集（离线）
millionaire provider init my_source --dataset bars:1d --market SH,SZ --json
millionaire provider check my_source --json                        # L1+L2+L3 数据风洞
millionaire provider register my_source --json                     # 普通注册仅接受当前指纹 PASS；ACCEPTED 需 Web 管理员明确确认轻微差异
millionaire provider enable my_source --dataset bars:1d --market SH --interval 1d --json   # 若启用 bars:30m 需带 --interval 30m
millionaire provider sync my_source --dataset bars:1d --market SH --start 2024-01-01 --end 2024-12-31 --json
millionaire provider list --json
```

退出码：`0` 成功/`PASS`，`2` 参数或契约错误（含 `NOT_WRITABLE`、未启用的切片、拒绝的请求或 `registry.json` 损坏），`3` 风洞 `FAIL`，`4` 证据不足（`INCONCLUSIVE`/`STALE`/`UNVERIFIED`，以及子进程失败、超时、取消或切片异常的 `PARTIAL`/`FAILED`）。部分切片已经写入但另一些切片失败时仍返回 `4`，因为这表示同步证据不完整，不是参数契约错误。Web 管理员确认后，注册表可以保存 `ACCEPTED` 状态；它表示仅由成交量或成交额轻微跨源取整造成的差异已被明确接受，仍绑定当前源码、声明、样本和校验器指纹。`ACCEPTED` 是注册表状态，不改变普通 `check/register` 的风洞退出码。

`sync` 只允许已注册且当前指纹为 `PASS` 或已明确接受轻微差异的 `ACCEPTED` Provider。它只写启用表里归属于该 Provider 的键，遇到别人的键会报 `not_enabled` 而不覆盖；超出该切片所属市场的行会被过滤并记为 `refused_market_rows:*`，请求携带的 `assets` 范围也由框架侧强制过滤并统计 `refused_assets`。当前可写入 `calendar`、`security_list`、`bars:1d`（落盘到 `data/bars/daily`，固定 12 列物理 schema；写入时按 `(date, asset)` 合并 `read_bars_1d`/`read_adj_factor`/`read_limit_price` 及可用的 `read_st_status`，缺必需值拒绝落盘）、`bars:30m`（落盘到 `data/bars/minute30`，固定 8 列物理 schema；声明不可用时跳过且不覆盖既有 30 分钟线）和 `st_status`/`limit_price`/`adj_factor`（落盘到 `data/aux/<dataset>`）；`security_history` 仅保留 schema。Provider 一旦被启用，其所属数据类型/市场的切片即归该 Provider 所有，内置源停止写这些切片；读取仍融合在同一份本地存储中，不区分来源。注册记录保存完整能力声明、自定义目录解析后的 `source_path`、样本版本与内容摘要、校验器版本和指纹；任一输入变化（包括同版本样本内容变化、样本文件校验失败或自定义目录源文件被删除）都会显示 `STALE` 并要求重新 `check`/`register`。若 `<config_dir>/providers/registry.json` 结构损坏或为非法 JSON，加载会显式抛出 `ProviderRegistryError`（CLI 退出码 `2` 并给出修复/清理提示），不会静默回退到内置数据源。

`check` 与 `register` 默认在受控子进程中导入 Provider 并完成 L1/L2/L3：CLI 父进程只消费子进程返回的报告与声明元数据，不把 Provider 模块载入自身进程。注册的源码与样本复核仍在 registry 事务锁内进行，因此“检查后源码/样本被改动”会被拒绝而不是记成新证据；子进程超时、超内存或崩溃按“证据不足”处理，绝不写成 `PASS`。这是进程隔离，不是操作系统级沙箱。

`list` 同样经隔离子进程发现；子进程超时、超预算或崩溃时输出 `DISCOVERY_FAILED` 诊断并返回退出码 `4`，不会把失败伪装成“没有 Provider”的空列表。

`sync` 默认在受控子进程中导入 Provider、执行读取与写入。CLI 父进程只传入已解析的绝对配置目录与数据目录、`--start/--end/--dataset/--market` 筛选以及执行预算，并只接收结构化 `SyncPlan`/诊断（含 `written_slices` 与 `failed_slices`），不导入 Provider、不反序列化可执行对象。子进程在写入前验证注册状态、当前完整指纹和启用键所有权：未注册/非当前 `PASS` 返回 `4`，未拥有的键输出 `not_enabled` 且不覆盖。部分切片成功而部分失败返回 `partial`（CLI 状态 `PARTIAL`/`SYNC_PARTIAL`，退出码 `4`），全部失败返回 `failed`（`FAILED`/`SYNC_FAILED`，退出码 `4`），子进程超时、超内存或取消分别输出 `SYNC_TIMEOUT`/`SYNC_MEMORY`/`SYNC_CANCELLED`（退出码 `4`），绝不报成功；若此前已写入合法切片，这些分区会保留，重跑是幂等覆盖，不声称跨数据集全部回滚。`sync` 的进程隔离同样不是操作系统级沙箱。

`enable` 还要在受控子进程中确认 Provider **当前**仍能正常导入并给出有效声明：启用 `bars:1d`/`bars:30m` 时要求传入 `--interval`，并自动在 CLI、Web 与 AI 工坊上触发 D-42 30m/日线一致性检查（持久化至 `<config_dir>/consistency_report.json`，非阻塞 `OK`/`WARN`）。受控发现超时、失败、未返回该 Provider，或报告的源码哈希与当前文件不一致时，一律拒绝并提示重新 `check`/`register`，不会退回使用注册时保存的声明，也不会写 registry。Web 父进程始终不导入 Provider 代码。

## AI 工坊与数据源页的接入/切换

本次更新了 v3 的 `st_status` 和 `limit_price` 样本。旧报告的样本指纹不匹配时会标为 `STALE`，请重新运行风洞并更新注册记录。ST 验证按样本交易日分别读取当日名单，各日使用相同的证券范围。复权预检按月读取日期、证券和复权因子，汇总有效性、行数和每只证券最后一个非空因子，避免整库排序。

AI 工坊完成风洞与注册后不再自动启用或同步，而是在会话中询问用户选择 **「立即接入」** 或 **「稍后切换」**；选择稍后可在「系统维护 → 数据源 → 自定义数据源」点击幽灵样式（`q-btn q-btn--sm q-btn--ghost`）的 **「接入」/「切换」** 按钮继续。接入/切换共用同一事务服务：在隔离子进程中做覆盖率预检（5 个必需数据集全部声明并过风洞、可选数据集的可用/不可用状态；`st_status` 缺失仅警告、`bars:30m` 不可用仅提示 `daily_only` 且不覆盖既有 30 分钟线数据源），并与复权预检解耦——复权阶段只调用 `read_adj_factor`，跳过已退市资产，仅对仍在市资产取最后重叠交易日 `t_a` 计算 `k_a = f_new(t_a)/f_old(t_a)`，且预检不落盘；通过后才按资产改写旧 `adjust`（保留备份与回滚）、启用该 Provider 全部声明切片、仅取消涉及被切换数据集的旧同步任务，并创建一个只追加新日期数据的同步任务（任务参数记录 `provider_id`）。任何启用或同步创建失败都会恢复注册表与因子改写；切换记录持久化在配置目录的 `provider_switches.json` 中，可查询状态、失败原因并重试，重复提交不会重复创建任务。既有数据不做迁移，也不做旧数据源自动回退。

## 当前实现状态

| 能力 | 状态 |
| --- | --- |
| 7 方法分数据集契约、L1/L2/L3 风洞（含 `adj_factor` 13 股样本乘性连续性）、预检/复权解耦与原子 12 列日线合表 | 已实现（v0.6-006 Phase 1） |
| `provider init/check/register/enable/sync/list`、`sample install` | 已实现 |
| 通用自定义数据源凭证（`/system/datasource/#provider-secrets`、`0600` 原子存储、按 `env_requirements` 最小权限注入、AI 工坊 `missing_env` → 待配置凭证 → “已保存”闭环） | 已实现（v0.6-006 Phase 2） |
| 内置 Tushare（核心数据集与历史辅助字段）与 BaoStock（沪深 `bars:30m` 与部分日线能力）映射 | 已实现，离线夹具验收 |
| Web 数据源页 | 已实现：列表经隔离子进程发现；接入/切换（覆盖预检、复权换算、启用、append 同步与失败回滚）与 CLI 共用服务；自定义数据源凭证卡片（管理员可增/改/删除，非管理员仅看掩码）；损坏 `registry.json` 展示红色自救横幅；启用后展示 30m/日线一致性状态 |
| 初始化向导 30 分钟线 | 已实现（向导只检测权限，核心历史完成后自动以低优先级启动 `all_shsz` 后台续传；`none` 可显式延后；完成后执行 30m/日线一致性检查）；向导第 5 步、下载进度对话框、完成页与数据源页展示 BaoStock 本地用量观测（本机当日预留计数），并明确标注“BaoStock 未提供公开额度接口，远端剩余预算无法展示”，日预算上限只作为代码默认值说明而非本次生效上限；记录缺失、损坏或非普通文件时降级提示，不伪造精确剩余额度 |
| 初始化向导数据源步骤 | 已实现：只读检查 `providers/registry.json`；结构损坏时展示 `provider_registry_corrupt` 红色提示与修复说明（不修改、清空或回显文件内容），健康/无该文件时不提示 |
| 多 Provider 接入/切换 | 已实现手动接入/切换及失败回滚；运行中自动回退不做（见路线图） |

内置 Provider 的真实源证据在 `tests/live`（`live_data` 标记）单独记录，不作为离线门禁。

## 回测/研究启动前的数据就绪预检

Web 回测表单与 CLI `millionaire backtest run` 共用同一入口：先合并策略默认值、所选因子组合和显式参数，再用**生效后的**标的池、市场、起止日期和周期检查每个 `REQUIRED_DATASETS` 项。

- 显式 `symbols`/`pool`/`custom_assets` 决定市场；`index_pit` 用已落地的指数成分快照；`market_cap_trim` 等全市场池用证券主数据（`data/stock_list.parquet`）的市场集合，不会因为本地只有 SH 日线就把“全市场”缩成 SH。
- 来源检查按市场逐个进行：已启用的扩展 Provider 必须以当前指纹 `PASS`（或已接受轻微差异的 `ACCEPTED`）且声明覆盖该数据集/市场/周期；未启用时回退到当前配置的内置源能力矩阵（Tushare 核心与辅助数据能力；BaoStock 覆盖 SH/SZ 的 `calendar`/`security_list`/`bars:1d`/`st_status`/`adj_factor` 及 `bars:30m`，不含 `limit_price` 与北交所），空/缺失 `registry.json` 不直接放行。结构损坏的 `registry.json` 在就绪预检中表现为 `provider_registry_corrupt` 缺口（附 `registry.json` 自救提示，CLI 退出码 `4`），不会抛未分类异常，也不会被自动清理或修复。
- 本地覆盖必须落在请求区间和请求市场/标的：系统按**逐 `(market × trading_day)`** 校验交易日覆盖完整性（而非“目录非空或仅有单行即放行”），并对 `bars:1d`/`bars:30m`/`st_status`/`limit_price`/`adj_factor`/`security_history`/`calendar`/`security_list` 中的损坏或 schema 异常文件报告 `corrupt_partition` 缺口。ST/涨跌停/复权接受 `data/aux/*`、`data/limit_price`、`data/stock_status_pit.parquet`、`data/adj_factor.parquet` 及日线融合列（`is_st`、`up_limit`/`down_limit`、`adjust` 及对应状态列）。
- 失败时不启动回测，返回逐数据集/市场的缺口和补齐入口（`provider enable`、`provider check/register`、`provider sync` 或初始化向导）。CLI 以 `INSUFFICIENT_DATA` 信封、退出码 `4` 返回；Web 在向导弹窗内显示同一诊断。
- 30 分钟策略仍保留原有的“已收盘分钟线”整段覆盖检查；工坊/风洞的离线样本例外只作用于它们自己的隔离市场，不透传给常规 Web/CLI 请求。
