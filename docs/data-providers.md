# 数据集与 Provider

Millionaire 不内置也不分发真实行情数据。它提供统一的六项最小数据集契约，由你（或借助 AI）用 Provider 把外部数据源接进来。

## 六项最小数据集

| 数据集 ID | 内容 | 必需 |
| --- | --- | --- |
| `calendar` | 交易日历（按交易所，含提前收盘） | 是 |
| `security_list` | 证券列表与时点（PIT）上市区间 | 是 |
| `bars:1d` | 日线行情 | 是 |
| `st_status` | 每日 ST 状态 | 是 |
| `limit_price` | 每日涨跌停价 | 是 |
| `adj_factor` | 累计复权因子 | 是 |
| `bars:30m` | 30 分钟行情 | 否 |
| `security_history` | 名称/状态历史 | 否 |

“必需”是系统级要求：已启用的 Provider 组合要覆盖全部核心数据集，回测才可运行。单个 Provider 只对**它声明的数据集**负责，只提供 `st_status` 也合法。

## 单位与缺失语义

- 价格：元，原始未复权价；不做舍入。
- 成交量：手（1 手 = 100 股）。
- 成交额：千元。
- 未知值写 `NULL`，原因写进 `*_status`（`ok`/`suspended`/`no_permission`/`unpublished`/`not_applicable`）。禁止用 `0`、`1.0`、`False` 表示未知。
- 30 分钟 bar 的 `date` 是**收盘时刻**（`10:00` 表示 09:30–10:00），带 `Asia/Shanghai` 时区。

完整契约见 [SQEP](SQEP.md) 以及代码定义 `quantide/data/datasets/schema.py` 与 `quantide/data/datasets/ports.py`（仓内设计文档位于 `.louke/project/specs/v0.5-002-data-sources/interfaces.md`）。

## Provider 目录

Provider 是 `provider_dir`（默认 `<app_config_dir>/providers/`）下的单层 `.py` 文件，文件名等于 `provider_id`。每个文件导出 `PROVIDER_PLUGIN`：

```python
from quantide.data.datasets.ports import DatasetCapability, ProviderPlugin
from quantide.data.datasets.schema import empty_frame


def read(request):
    return empty_frame(request.dataset)   # 按 request.dataset 分发


PROVIDER_PLUGIN = ProviderPlugin(
    provider_id="my_st",
    display_name="我的 ST 数据",
    version="1.0.0",
    capabilities=(DatasetCapability(dataset="st_status", markets=("SH", "SZ")),),
    read=read,
)
```

一个 `read` 服务所有声明的数据集；框架把它适配成按数据集的小端口，未声明的（数据集, 市场, 周期）在进入你的代码前就被拒绝。

### 执行隔离与已知限制

Provider 的所有生产入口（Web 列表/启用、CLI `list/check/register/sync`、AI 工坊工具）都在受控子进程里执行你的代码，子进程有超时与内存预算，工作目录切到临时目录。静态扫描会在比较之前对 `quantide.*` 导入执行**严格白名单**（`SCAN_VERSION = "1.2.0"`，随 `CHECKER_VERSION = "1.1.0+scan-1.2.0"` 进入指纹，规则收紧后旧 `PASS` 会降级为 `STALE`），拒绝以下源码并判 `FAIL`：引用样本集路径的字面量、超过 50 项的单个字面量、相对导入、导入白名单（`quantide.data.datasets.ports` / `quantide.data.datasets.schema` / `quantide.data.datasets.errors`）之外的任何 `quantide` 或 `quantide.*` 模块（含通过包属性访问内部子模块）、访问 `sys.modules`/`sys.__dict__`/`getattr(sys, ...)`/`vars(sys)`、访问 `__builtins__`/`__globals__`/`__subclasses__` 等受禁属性（含 `getattr(..., ...)` 绕过）、导入 `importlib`/`builtins`/`_imp`/`runpy`（含任意子模块与别名），以及 `__import__`/`exec`/`eval`/`compile` 等动态执行入口。

**已知限制（v0.5）**：子进程目前只清理名字里带 `SAMPLE` 的环境变量；`TUSHARE_TOKEN`、`QUANTIDE_*` 等其它密钥/配置变量**仍会传给 Provider 子进程**。Provider 是你或 AI 自己写的代码，请只从可信来源获取 Provider，不要在其中把你未授权的凭据外发。是否清理全部密钥变量将在 v0.6 一并决定。子进程结果以 JSON 回传（`pl.DataFrame` 走 IPC 旁文件）；旁文件路径由父进程预先分配并校验（含 `O_NOFOLLOW` 常规文件校验、64 MiB 大小上限，以及 `memory_map=False` 内存解码），父进程不再反序列化任意对象。

## 命令

```bash
millionaire sample install --json                                  # 安装验收样本集（离线）
millionaire provider init my_st --dataset st_status --market SH,SZ --json
millionaire provider check my_st --json                            # L1+L2+L3 数据风洞
millionaire provider register my_st --json                         # 仅接受当前指纹 PASS
millionaire provider enable my_st --dataset st_status --market SH --json   # 若启用 bars:1d/bars:30m 需带 --interval
millionaire provider sync my_st --start 2024-01-01 --end 2024-12-31 --json
millionaire provider list --json
```

退出码：`0` 成功/`PASS`，`2` 参数或契约错误（含 `NOT_WRITABLE`、`PARTIAL` 含拒绝切片，或 `registry.json` 损坏），`3` 风洞 `FAIL`，`4` 证据不足（`INCONCLUSIVE`/`STALE`/`UNVERIFIED`，以及子进程失败或切片异常的 `PARTIAL`/`FAILED`）。

`sync` 只允许已注册且当前指纹 `PASS` 的 Provider，且**当前仅将四项辅助数据集（`st_status`、`limit_price`、`adj_factor`、`security_history`）落盘到 `data/aux/<dataset>`**：它只写启用表里归属于它的键，遇到别人的键会报 `not_enabled` 而不覆盖；超出该切片所属市场的行会被过滤并记为 `refused_market_rows:*`；对 `bars:1d`、`bars:30m`、`calendar`、`security_list` 等非 aux 数据集不落盘并返回 `rows_written=0` 与 `not_writable`（全为不可写时 CLI 返回 `NOT_WRITABLE`、退出码 `2`）。注册记录保存完整能力声明、自定义目录解析后的 `source_path`、样本版本与内容摘要、校验器版本和指纹；任一输入变化（包括同版本样本内容变化、样本文件校验失败或自定义目录源文件被删除）都会显示 `STALE` 并要求重新 `check`/`register`。若 `<config_dir>/providers/registry.json` 结构损坏或为非法 JSON，加载会显式抛出 `ProviderRegistryError`（CLI 退出码 `2` 并给出修复/清理提示），不会静默回退到内置数据源。

`check` 与 `register` 默认在受控子进程中导入 Provider 并完成 L1/L2/L3：CLI 父进程只消费子进程返回的报告与声明元数据，不把 Provider 模块载入自身进程。注册的源码与样本复核仍在 registry 事务锁内进行，因此“检查后源码/样本被改动”会被拒绝而不是记成新证据；子进程超时、超内存或崩溃按“证据不足”处理，绝不写成 `PASS`。这是进程隔离，不是操作系统级沙箱。

`list` 同样经隔离子进程发现；子进程超时、超预算或崩溃时输出 `DISCOVERY_FAILED` 诊断并返回退出码 `4`，不会把失败伪装成“没有 Provider”的空列表。

`sync` 默认在受控子进程中导入 Provider、执行读取与写入。CLI 父进程只传入已解析的绝对配置目录与数据目录、`--start/--end/--dataset/--market` 筛选以及执行预算，并只接收结构化 `SyncPlan`/诊断（含 `written_slices` 与 `failed_slices`），不导入 Provider、不反序列化可执行对象。子进程在写入前验证注册状态、当前完整指纹和启用键所有权：未注册/非当前 `PASS` 返回 `4`，未拥有的键输出 `not_enabled` 且不覆盖。部分切片成功而部分失败返回 `partial`（CLI 状态 `PARTIAL`/`SYNC_PARTIAL`，退出码 `4`），全部失败返回 `failed`（`FAILED`/`SYNC_FAILED`，退出码 `4`），子进程超时、超内存或取消分别输出 `SYNC_TIMEOUT`/`SYNC_MEMORY`/`SYNC_CANCELLED`（退出码 `4`），绝不报成功；若此前已写入合法切片，这些分区会保留，重跑是幂等覆盖，不声称跨数据集全部回滚。`sync` 的进程隔离同样不是操作系统级沙箱。

`enable` 还要在受控子进程中确认 Provider **当前**仍能正常导入并给出有效声明：启用 `bars:1d`/`bars:30m` 时要求传入 `--interval`，并自动在 CLI、Web 与 AI 工坊上触发 D-42 30m/日线一致性检查（持久化至 `<config_dir>/consistency_report.json`，非阻塞 `OK`/`WARN`）。受控发现超时、失败、未返回该 Provider，或报告的源码哈希与当前文件不一致时，一律拒绝并提示重新 `check`/`register`，不会退回使用注册时保存的声明，也不会写 registry。Web 父进程始终不导入 Provider 代码。

## 当前实现状态

| 能力 | 状态 |
| --- | --- |
| 数据集 schema、端口、L1/L2/L3 风洞、样本集 | 已实现（v0.5-002） |
| `provider init/check/register/enable/sync/list`、`sample install` | 已实现 |
| 内置 Tushare（六项核心）与 BaoStock（沪深 `bars:30m` 与部分日线能力）映射 | 已实现，离线夹具验收 |
| Web 数据源页 | 已实现：列表经隔离子进程发现；启用/替换与 CLI 共用 registry；损坏 `registry.json` 展示红色自救横幅；启用后展示 30m/日线一致性状态 |
| 初始化向导 30 分钟线三档 | 已实现（`example_pool` 默认 / `all_shsz` 后台续传 / `none`，完成后自动执行 30m/日线一致性检查）；向导第 5 步、下载进度对话框、完成页与数据源页展示 BaoStock 本地用量观测（本机当日预留计数），并明确标注“BaoStock 未提供公开额度接口，远端剩余预算无法展示”，日预算上限只作为代码默认值说明而非本次生效上限；记录缺失、损坏或非普通文件时降级提示，不伪造精确剩余额度 |
| 初始化向导数据源步骤 | 已实现：只读检查 `providers/registry.json`；结构损坏时展示 `provider_registry_corrupt` 红色提示与修复说明（不修改、清空或回显文件内容），健康/无该文件时不提示 |
| 多 Provider 热切换 / 自动回退 | 不做（见路线图） |

内置 Provider 的真实源证据在 `tests/live`（`live_data` 标记）单独记录，不作为离线门禁。

## 回测/研究启动前的数据就绪预检

Web 回测表单与 CLI `millionaire backtest run` 共用同一入口：先合并策略默认值、所选因子组合和显式参数，再用**生效后的**标的池、市场、起止日期和周期检查每个 `REQUIRED_DATASETS` 项。

- 显式 `symbols`/`pool`/`custom_assets` 决定市场；`index_pit` 用已落地的指数成分快照；`market_cap_trim` 等全市场池用证券主数据（`data/stock_list.parquet`）的市场集合，不会因为本地只有 SH 日线就把“全市场”缩成 SH。
- 来源检查按市场逐个进行：已启用的扩展 Provider 必须以当前指纹 `PASS` 且声明覆盖该数据集/市场/周期；未启用时回退到当前配置的内置源能力矩阵（Tushare 六项核心；BaoStock 覆盖 SH/SZ 的 `calendar`/`security_list`/`bars:1d`/`st_status`/`adj_factor` 及 `bars:30m`，不含 `limit_price` 与北交所），空/缺失 `registry.json` 不直接放行。结构损坏的 `registry.json` 在就绪预检中表现为 `provider_registry_corrupt` 缺口（附 `registry.json` 自救提示，CLI 退出码 `4`），不会抛未分类异常，也不会被自动清理或修复。
- 本地覆盖必须落在请求区间和请求市场/标的：系统按**逐 `(market × trading_day)`** 校验交易日覆盖完整性（而非“目录非空或仅有单行即放行”），并对 `bars:1d`/`bars:30m`/`st_status`/`limit_price`/`adj_factor`/`security_history`/`calendar`/`security_list` 中的损坏或 schema 异常文件报告 `corrupt_partition` 缺口。ST/涨跌停/复权接受 `data/aux/*`、`data/limit_price`、`data/stock_status_pit.parquet`、`data/adj_factor.parquet` 及日线融合列（`is_st`、`up_limit`/`down_limit`、`adjust` 及对应状态列）。
- 失败时不启动回测，返回逐数据集/市场的缺口和补齐入口（`provider enable`、`provider check/register`、`provider sync` 或初始化向导）。CLI 以 `INSUFFICIENT_DATA` 信封、退出码 `4` 返回；Web 在向导弹窗内显示同一诊断。
- 30 分钟策略仍保留原有的“已收盘分钟线”整段覆盖检查；工坊/风洞的离线样本例外只作用于它们自己的隔离市场，不透传给常规 Web/CLI 请求。
