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

完整契约见 [SQEP](SQEP.md) 与规格 `interfaces.md`。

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

## 命令

```bash
millionaire sample install --json                                  # 安装验收样本集（离线）
millionaire provider init my_st --dataset st_status --market SH,SZ --json
millionaire provider check my_st --json                            # L1+L2+L3 数据风洞
millionaire provider register my_st --json                         # 仅接受当前指纹 PASS
millionaire provider enable my_st --dataset st_status --market SH --json
millionaire provider sync my_st --start 2024-01-01 --end 2024-12-31 --json
millionaire provider list --json
```

退出码：`0` 成功/`PASS`，`2` 参数或契约错误，`3` 风洞 `FAIL`，`4` 证据不足（`INCONCLUSIVE`/`STALE`/`UNVERIFIED`）。

`sync` 只允许已注册且当前指纹 `PASS` 的 Provider；它只写启用表里归属于它的键，遇到别人的键会报 `not_enabled`，不会覆盖。

## 当前实现状态

| 能力 | 状态 |
| --- | --- |
| 数据集 schema、端口、L1/L2/L3 风洞、样本集 | 已实现（v0.5-002） |
| `provider init/check/register/enable/sync/list`、`sample install` | 已实现 |
| 内置 Tushare（六项核心）与 BaoStock（`bars:30m`）映射 | 已实现，离线夹具验收 |
| Web 数据源页 | 规划中 |
| 初始化向导 30 分钟线三档 | 规划中 |
| 多 Provider 热切换 / 自动回退 | 不做（见路线图） |

内置 Provider 的真实源证据在 `tests/live`（`live_data` 标记）单独记录，不作为离线门禁。
