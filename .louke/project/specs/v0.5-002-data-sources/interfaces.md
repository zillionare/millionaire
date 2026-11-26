# 最小量化数据集与多 Provider 无损接入 — 接口契约（Interfaces）

- 状态：`Draft for implementation`，与[主规格](spec.md)同步演进。
- 关联：[用户故事](story.md)、[主规格](spec.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。

## 1. 数据集规范与标准 schema

模块 `quantide/data/datasets/schema.py`。所有列名与 dtype 是唯一事实来源，读取方不得各自定义。

### 1.1 数据集 ID、主键与区域

| 数据集 ID | 主键 | 类别 | 必需 | 近期层 L2 下限 |
| --- | --- | --- | --- | --- |
| `calendar` | `exchange`, `date` | 核心 | 是 | 30 行 / 3 交易日 |
| `security_list` | `asset` | 核心 | 是 | 20 行 |
| `bars:1d` | `date`, `asset` | 核心 | 是 | 200 行 / 3 交易日 |
| `bars:30m` | `date`, `asset` | 可选 | 否 | 200 行 / 3 交易日 |
| `st_status` | `date`, `asset` | 核心 | 是 | 60 行 / 3 交易日 |
| `limit_price` | `date`, `asset` | 核心 | 是 | 60 行 / 3 交易日 |
| `adj_factor` | `date`, `asset` | 核心 | 是 | 60 行 / 3 交易日 |
| `security_history` | `asset`, `valid_from` | 可选 | 否 | 5 行 |

- 下限按数据集各自设定；`calendar` 与 `security_list` 是低频数据，不能用行量门槛把它们卡成永久 `INCONCLUSIVE`。
- 声明覆盖范围与样本集不相交时判 `INCONCLUSIVE`，不判 `PASS`。

### 1.2 传输 schema（Provider 端口契约）

```python
# calendar
exchange: Utf8            # "SSE" | "SZSE" | "BSE"
date: Date
is_open: Boolean
prev_trade_date: Date | None
next_trade_date: Date | None
close_time: Utf8 | None   # "15:00"；提前收盘记录实际收盘时刻
is_early_close: Boolean

# security_list
asset: Utf8               # "600519.SH"
exchange: Utf8            # "SH" | "SZ" | "BJ"
sec_type: Utf8            # "stock" | "fund" | "index" ...
list_date: Date
delist_date: Date | None
list_status: Utf8         # "L" | "D" | "P"
name: Utf8 | None         # 展示用当前值，无 PIT 语义
pinyin: Utf8 | None       # 同上

# bars:1d（原始未复权价，见 §1.5）
date: Date
asset: Utf8
open/high/low/close: Float64 | None   # 元；price_status != "ok" 时全为 None
volume: Float64 | None                # 手
amount: Float64 | None                # 千元
price_status: Utf8                    # ok/suspended/no_permission/unpublished/not_applicable
turnover_rate: Float64 | None         # 百分数；可选扩展字段
turnover_status: Utf8 | None          # 有 turnover_rate 列时必须存在

# bars:30m（原始未复权价；date 为 bar 收盘时刻，沿用既有 MinuteBars 约定）
date: Datetime("us", "Asia/Shanghai")  # bar 收盘时刻，如 10:00 表示 09:30–10:00
asset: Utf8
open/high/low/close: Float64 | None   # price_status != "ok" 时全为 None
volume: Float64 | None
amount: Float64 | None
price_status: Utf8

# st_status
date: Date
asset: Utf8
is_st: Boolean | None                 # None = 未知
status: Utf8                          # ok/suspended/no_permission/unpublished/not_applicable
reason: Utf8 | None
effective_date: Date | None

# limit_price
date: Date
asset: Utf8
up_limit: Float64 | None
down_limit: Float64 | None
status: Utf8
limit_type: Utf8 | None
source: Utf8 | None

# adj_factor
date: Date
asset: Utf8
adjust: Float64 | None
status: Utf8
factor_type: Utf8 | None
anchor_date: Date | None

# security_history（可选）
asset: Utf8
valid_from: Date
valid_to: Date | None
name: Utf8 | None
status: Utf8                          # listed/suspended_listing/delisting_period
ann_date: Date | None
change_reason: Utf8 | None
```

### 1.3 缺失语义

- `*_status` 取值集合固定为 `{"ok", "suspended", "no_permission", "unpublished", "not_applicable"}`；其它取值在 L1 判 `FAIL`。
- **`ok`**：对应数值列必须全部非空（`bars:*` 要求 OHLCV+amount 全部非空）。
- **`suspended`**（仅 `bars:*` 允许）：**行保留**，`volume`/`amount` 保留供应商原值（通常 `0`，允许 `0.0`），OHLC **必须全为 `NULL`**。这是与“当日有成交但收平”的唯一区分：后者 `price_status="ok"` 且 OHLC 全非空。
- **`no_permission` / `unpublished` / `not_applicable`**：数值列必须为 `NULL`。例如没有限价权限时 `up_limit`/`down_limit` 为 `NULL` 且 `status="no_permission"`；确实没有涨跌停限制时 `status="not_applicable"`。
- 读取方不得用 `0`、`1.0`、`False` 替代 `NULL`。
- 0 行空表不能携带任何行级 `status`。Provider 若整体不具备某数据集的权威数据（如 BaoStock 无权威限价），应在能力声明中**不声明** `limit_price`，被请求时返回 `NOT_SUPPORTED`，而不是返回带状态值的空表。

### 1.4 市场代码映射

| 声明/配置 | 日历 `exchange` | 资产后缀 |
| --- | --- | --- |
| `SH` | `SSE` | `.SH` |
| `SZ` | `SZSE` | `.SZ` |
| `BJ` | `BSE` | `.BJ` |

### 1.5 价格口径

- `bars:1d`/`bars:30m` 传输的是**原始未复权价**；复权由 `adj_factor` 在读取层按累计因子计算，Provider 不得预先复权，也不得在传输时乘 `adjust`。
- `adj_factor` 的 `factor_type` 记录供应商口径（`cumulative`/`point`/`event`），`anchor_date` 记录锚点；两者为可选扩展列，缺失时读取方按 `cumulative` 处理并记警告。不跨 Provider 比较数值。

## 2. Provider 插件契约

### 2.1 目录与文件

- `provider_dir` 默认为 `ensure_app_config_dir() / "providers"`，经 `external_runtime_path` 校验拒绝源码树内部。
- 每个 Provider 一个单层 `.py` 文件，文件名即 `provider_id`，匹配 `^[a-z][a-z0-9_]{2,63}$`。

### 2.2 声明结构

```python
from dataclasses import dataclass, field
from typing import Literal, Protocol
import polars as pl

DatasetId = Literal[
    "calendar", "security_list", "bars:1d", "bars:30m",
    "st_status", "limit_price", "adj_factor", "security_history",
]


@dataclass(frozen=True)
class DatasetCapability:
    dataset: DatasetId
    markets: tuple[str, ...]                 # ("SH", "SZ")
    sec_types: tuple[str, ...] = ("stock",)
    interval: str | None = None              # bars:* 必填；其它数据集为 None
    start: str | None = None                 # "2016-01-04"；None 表示不声明下界
    end: str | None = None
    fields: tuple[str, ...] = ()             # 标准字段名
    units: dict[str, str] = field(default_factory=dict)   # {"volume": "hand", "amount": "thousand_cny"}
    timezone: str = "Asia/Shanghai"
    pit: bool = True
    rate_limit: str | None = None            # 如 "120 req/min"
    permission: str | None = None            # 如 "tushare 2000 积分"


class ReadFn(Protocol):
    def __call__(self, request: "DatasetRequest") -> pl.DataFrame: ...


@dataclass(frozen=True)
class ProviderPlugin:
    provider_id: str
    display_name: str
    version: str
    capabilities: tuple[DatasetCapability, ...]
    read: ReadFn                              # 唯一读取入口，按 request.dataset 分发
    env_requirements: tuple[str, ...] = ()    # 只写变量名，不写值
    allowed_hosts: tuple[str, ...] = ()
```

### 2.3 读取请求与返回值

```python
@dataclass(frozen=True)
class DatasetRequest:
    dataset: DatasetId
    markets: tuple[str, ...] = ()
    assets: tuple[str, ...] = ()
    start: str | None = None                 # "YYYY-MM-DD"
    end: str | None = None
    interval: str | None = None
```

- 返回必须匹配 §1.2 中该数据集的 schema；无数据返回**带标准列的空表**。
- 未声明的（数据集, 市场, 周期）组合由适配层 `ProviderDatasetPorts` 在调用前拦截并抛 `NotSupportedError`，不进入 Provider 代码。
- 错误异常（均由 Provider 抛出，框架映射为 §5 的 `diagnostics[].code`）：
  `NoPermissionError`、`InvalidCredentialError`、`RateLimitedError`、`NetworkError`、`EmptyResponseError`、`SchemaMismatchError`、`NotSupportedError`、`ProviderTimeoutError`、`BudgetExceededError`。

### 2.4 注册表

`<app_config_dir>/providers/registry.json`：

```json
{
  "schema_version": "1.0",
  "providers": {
    "my_st": {
      "provider_id": "my_st",
      "version": "1.0.0",
      "source_hash": "...",
      "sample_version": "v1",
      "sample_digest": "...",
      "checker_version": "1.0.0",
      "fingerprint": "...",
      "status": "PASS",
      "checked_at": "2026-11-24T01:00:00+09:00",
      "capabilities": [
        {
          "dataset": "st_status",
          "markets": ["SH", "SZ"],
          "sec_types": ["stock"],
          "interval": null,
          "start": null,
          "end": null,
          "fields": [],
          "units": {},
          "timezone": "Asia/Shanghai",
          "pit": true
        }
      ]
    }
  },
  "enabled": {
    "st_status|SH|-": "my_st",
    "st_status|SZ|-": "my_st",
    "bars:1d|SH|1d": "other"
  },
  "enable_history": [
    {"key": "st_status|SH|-", "previous": "old_st", "replaced_by": "my_st", "at": "2026-11-24T01:05:00+09:00"}
  ]
}
```

- `enabled` 的键是**单市场原子键** `dataset|market|interval`；非行情数据集 `interval` 写作 `-`。
- 同一键只允许一个值；替换时追加 `enable_history` 审计记录。
- `register` 只在 `fingerprint` 与当前源码/声明/样本集一致且 `status == "PASS"` 时写入；并发写入用文件锁 + 指纹比较交换，指纹不一致则拒绝。

### 2.5 指纹

```text
sample_digest = sha256(canonical_json({dataset: file_sha256, ...}))   # manifest 声明的每文件哈希
fingerprint   = sha256(canonical_json({
    source_hash, declared_capabilities, sample_version, sample_digest, checker_version
}))
```

- 任一输入变化 → 旧记录 `STALE`。`sample_digest` 保证**同版本号下篡改样本文件**也会失效，而不只是版本号变化才失效。
- `registry.json` 的 `ProviderRecord` 同时保存 `sample_digest` 与完整 `declared_capabilities`（参与指纹的每个字段）以及 `fingerprint`；enable/listing/sync 重算完整指纹后与记录比较，缺项或旧格式记录一律 `STALE` 并要求重新 `check`/`register`。

## 3. 数据风洞报告契约

### 3.1 报告结构

```python
@dataclass(frozen=True)
class ProviderWindTunnelReport:
    run_id: str
    provider_id: str
    status: Literal["PASS", "FAIL", "INCONCLUSIVE", "STALE", "UNVERIFIED"]
    fingerprint: str
    sample_version: str
    checker_version: str
    coverage: "CoverageReport"
    checks: tuple["WindTunnelCheck", ...]
    first_difference: "ProviderDifference | None"
    generated_at: str


@dataclass(frozen=True)
class CoverageReport:
    compared_start: str | None
    compared_end: str | None
    rows_compared: int
    days_compared: int
    cases_seen: tuple[str, ...]
    cases_missing: tuple[str, ...]
    declared_range: dict[str, tuple[str | None, str | None]]   # dataset -> (start, end)


@dataclass(frozen=True)
class WindTunnelCheck:
    check_id: str                            # "L1.contract" / "L2.sample" / "L3.invariants"
    layer: Literal["L1", "L2", "L3"]
    dataset: DatasetId
    required: bool
    status: Literal["PASS", "FAIL", "INCONCLUSIVE", "WARN", "NOT_APPLICABLE"]
    message: str
    sample_size: int | None = None
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderDifference:
    dataset: DatasetId
    asset: str
    date: str
    field: str
    expected: object
    got: object
    case: str | None
    hint: str | None
```

### 3.2 报告持久化

- 位置：`<app_config_dir>/provider-audit-reports/<run_id>.json`，原子写入。
- 保留 `sample_version`、`checker_version`、`source_hash`，供 `STALE` 判定。

### 3.3 容差

| 字段类 | 容差 |
| --- | --- |
| 价格、涨跌停 | **精确相等**：`abs(expected - got) <= 1e-9`（不做 0.01 取整放宽，否则漏检舍入） |
| 成交量（手） | 精确相等：`abs <= 1e-9` |
| 成交额（千元） | 相对误差 ≤ 1e-6 |
| 布尔（`is_open`/`is_st`/`is_early_close`） | 精确相等 |
| 日期/时间 | 精确相等（`dt` 按交易所时区比较） |
| `name`/`pinyin` | 不比较 |
| `adjust` | 只比较非空性与正负，不比较数值 |

### 3.4 判定阈值与覆盖下限

- **L2 行数下限**：按 §1.1 表逐数据集判定；低于该数据集的“行数 / 交易日”下限 → 该数据集 `INCONCLUSIVE`。
- **关键 case 覆盖**：按数据集定义必测 case 映射，Provider 声明覆盖的类别必须全部命中；命中率 < 100% → 该数据集 `INCONCLUSIVE`。

  | 数据集 | 必测 case（近期层） | 只在声明了对应市场时必测 |
  | --- | --- | --- |
  | `calendar` | `holiday_edge` | 任意 |
  | `security_list` | `listed`、`delisted`、`delisting_period` | 任意 |
  | `bars:1d` | `ex_dividend`、`ipo_first_day`、`suspended`、`resumed` | 任意 |
  | `bars:1d` | `limit_20pct` | 含 `SZ`（创业板）或 `SH`（科创板） |
  | `bars:1d` | `limit_30pct` | 含 `BJ` |
  | `bars:30m` | `lunch_edge`、`suspended` | 任意 |
  | `st_status` | `st_on`、`st_off` | 任意 |
  | `limit_price` | `limit_20pct` | 含 `SZ` 或 `SH` |
  | `limit_price` | `limit_30pct` | 含 `BJ` |
  | `adj_factor` | `ex_dividend` | 任意 |
  | `security_history` | `rename`、`code_change` | 任意 |

  - `suspended_listing` 是合法 status 值，但当前数据源没有真实样本，样本集不伪造该行（DECISIONS D-17），因此不作为必测 case。

  - **按声明市场裁剪**：必测 case 只在该 Provider 声明的市场集合内有意义。只做沪深的 Provider（如 BaoStock）不因缺 `limit_30pct`（北交所）被判 `INCONCLUSIVE`；只做北交所的 Provider 才必测 `limit_30pct`。
  - 历史层样本对某市场覆盖不足时（例如北交所 2021-11 才开市），该市场的历史 case 视为**不存在**而非缺失：不判 `INCONCLUSIVE`，也不判 `PASS` 依据；在覆盖报告 `cases_missing` 中不列出，只在 `notes` 里说明。近 3 年近期层仍按上面的必测规则执行。

- **历史层**：把样本行按日期与 Provider 声明区间取交集，交集非空的 case 参与比较；Provider 未声明覆盖某历史日期时不扣分，不把整层当作开关。
- **L3 抽样**：以 `sha256(provider_id + sample_version + checker_version)` 为种子，从**该 Provider 声明区间内、且不在样本集日期集合中**的本地日历交易日里固定抽 5 个；查询标的取自该 Provider 声明市场内的样本标的（不扫全市场，避免限频）。种子固定后结果确定可复现。命中休市日（本地日历判定为非交易日）时跳过并补抽下一个，不判失败。
- **L3 离线可判定性**：离线录制夹具按同一算法生成日期，因此断言可复现；Provider 若因限频/超时未能返回这些日期，记 `INCONCLUSIVE`（`rate_limited`/`timeout`），不判 `FAIL`。
- **L3 按声明裁剪**：Provider 只覆盖单一数据集时，只跑该数据集能独立判定的不变量（如 `high >= max(open, close)`、`adjust > 0`、重复取数一致）；依赖跨数据集的项（日线 ⊆ 日历、限价区间）只在相关 Provider 同时声明了所需数据集时执行，否则记为 `NOT_APPLICABLE` 而非 `FAIL`。
- **L3 判定**：任一适用的不变量失败 → `FAIL`；30 分钟聚合一致性失败 → `WARN`（记入报告，不单独降级）。（2026-11-26 维护者修订，见 D-42：聚合一致性按“首根 open / 末根 close 相等（容差 0.5 最小价位）、high/low 只要求包含关系、volume/amount 相对误差 ≤ 2%、一边停牌另一边有成交记差异”判定；检查由同一服务层函数供给数据风洞、本地跨源检查与初始化向导/enable 三个入口。）
- **整体**：任一 `required` 检查 `FAIL` → `FAIL`；无 `FAIL` 但存在 `required` 的 `INCONCLUSIVE` → `INCONCLUSIVE`；否则 `PASS`。

## 4. CLI 与 JSON 契约

### 4.1 命令

```text
millionaire sample install [--force] [--json]
millionaire provider list [--json]
millionaire provider init <provider_id> --dataset <id> [--dataset <id> ...] [--market SH,SZ] [--dir PATH] [--json]
millionaire provider check <provider_id_or_path> [--json]
millionaire provider register <provider_id> [--json]
millionaire provider enable <provider_id> --dataset <id> --market SH [--interval 1d|-] [--json]
millionaire provider sync <provider_id> --start YYYY-MM-DD --end YYYY-MM-DD [--json]
```

### 4.2 JSON 信封

沿用 `v0.5-001` 信封，新增字段：

```json
{
  "schema_version": "1.0",
  "command": "provider.check",
  "ok": false,
  "status": "FAIL",
  "exit_code": 3,
  "fingerprints": {
    "source_hash": "...",
    "sample_version": "v1",
    "checker_version": "1.0.0",
    "provider_fingerprint": "..."
  },
  "data": {
    "provider_id": "my_st",
    "coverage": {"compared_start": "2023-01-03", "compared_end": "2025-11-14", "rows_compared": 1840, "days_compared": 410, "cases_seen": ["st_on"], "cases_missing": ["st_off"]},
    "checks": [{"check_id": "L2.sample", "layer": "L2", "dataset": "st_status", "status": "FAIL"}]
  },
  "diagnostics": [
    {
      "code": "SAMPLE_MISMATCH",
      "message": "st_status 与样本集不一致",
      "first_difference": {
        "dataset": "st_status", "asset": "600519.SH", "date": "2024-05-15",
        "field": "is_st", "expected": true, "got": false, "case": "st_on",
        "hint": "疑似用当前名称回填历史 ST 状态"
      }
    }
  ]
}
```

### 4.3 退出码

| 退出码 | 语义 |
| --- | --- |
| `0` | 成功 / `PASS` / 注册成功 / 同步完成 |
| `2` | 参数、路径或契约错误；`not_supported`；**声明与请求不符**（在进入 Provider 前被拦截） |
| `3` | 风洞 `FAIL`，含 `schema_mismatch`（Provider 返回的表不符合 §1.2） |
| `4` | `INCONCLUSIVE` / `STALE` / `UNVERIFIED`，以及 `no_permission`/`invalid_credential`/`rate_limited`/`network_error`/`empty_response`/`timeout`/`budget_exceeded` |

### 4.4 脱敏

- 任何 `diagnostics`、`data`、日志不得包含 token 明文；只允许末 4 位或掩码。
- `provider check` 的输出不得包含 Provider 读取到的原始供应商响应。

## 5. 错误分类映射

| 异常 | `diagnostics[].code` | 风洞状态 | 退出码 |
| --- | --- | --- | --- |
| `NotSupportedError` | `not_supported` | — | `2` |
| `SchemaMismatchError` | `schema_mismatch` | `FAIL` | `3` |
| `NoPermissionError` | `no_permission` | `INCONCLUSIVE` | `4` |
| `InvalidCredentialError` | `invalid_credential` | `INCONCLUSIVE` | `4` |
| `RateLimitedError` | `rate_limited` | `INCONCLUSIVE` | `4` |
| `NetworkError` | `network_error` | `INCONCLUSIVE` | `4` |
| `EmptyResponseError` | `empty_response` | `INCONCLUSIVE` | `4` |
| `ProviderTimeoutError`（小输入） | `timeout` | `FAIL` | `3` |
| `ProviderTimeoutError`（大输入） | `timeout` | `INCONCLUSIVE` | `4` |
| `BudgetExceededError` | `budget_exceeded` | `INCONCLUSIVE` | `4` |

- “小输入”定义：单次请求样本行数 ≤ 500，或 Provider 自带黄金用例。其余为大输入。

## 6. 标准存储写入契约

### 6.1 日线合并分区（兼容既有消费方）

`data/bars/daily/partition_key_year=*/partition_key_month=*/*.parquet` 在既有 `open/high/low/close/volume/amount` 基础上增加：

| 列 | 来源数据集 | 缺失时 |
| --- | --- | --- |
| `price_status` | `bars:1d` | 必填 |
| `turnover_rate` + `turnover_status` | `bars:1d` 扩展 | 允许整列不存在 |
| `is_st` + `st_status` | `st_status` | `NULL` + `unpublished` |
| `up_limit` + `down_limit` + `limit_status` | `limit_price` | `NULL` + `unpublished` |
| `adjust` + `adj_status` | `adj_factor` | `NULL` + `unpublished` |

- “缺失时”列指的是**该 Provider 覆盖该数据集、但本行确实没有值**：默认写 `unpublished`，由 Provider 明确给出 `no_permission`/`not_applicable` 时以 Provider 为准。Provider 完全未声明该数据集时，列可以整列不存在，读取方按“未知”处理。

### 6.2 独立 aux 分区（日线缺行时）

`data/aux/<dataset>/partition_key_year=*/partition_key_month=*/*.parquet`，schema 与 §1.2 同名数据集一致（去掉 `date` 以外的日线列）。

- 只提供辅助数据集的 Provider：日线行存在时写日线分区列；日线行不存在时写 aux 分区，读取层按 `(date, asset)` 左连接。
- **读取优先级（确定性，单点规则，按“值列 + 状态列成对”判断）**：对同一 `(date, asset)` 的某个辅助字段：
  1. 若日线分区中该字段的 `*_status == "ok"`（即日线有确定值），以日线为准；
  2. 若日线分区中该字段的 `*_status` 为 `unpublished`（日线行存在但没有该值），取 aux 分区的非空值；aux 也为空则保留 `unpublished`；
  3. 若日线分区中该字段的 `*_status` 为 `no_permission`/`not_applicable`（供应商明确表示“无权限/不适用”），**以日线为准**，不被 aux 覆盖；
  4. 日线行不存在时直接用 aux。
  这条规则避免“用 `unpublished` 遮蔽 aux 有效值”，也避免“用 aux 旧值覆盖日线明确的 `not_applicable`”。不做按 `collected_at` 的运行时裁决。规则 1 与 2 同时有值时记 `aux_shadowed` 警告（便于发现冗余写入），仍按规则返回。
- `calendar` → `data/calendar.parquet`（增列 `exchange`/`close_time`/`is_early_close`）；`security_list` → `data/stock_list.parquet`（增列 `exchange`/`sec_type`/`list_status`）；`bars:30m` → `data/bars/minute30`。

### 6.3 写入规则

- 写入前校验主键唯一与覆盖，重复写入幂等。
- 失败不留下“已覆盖”标记；部分写入必须可识别并可重试。

## 7. 初始化向导 30 分钟线契约

```python
@dataclass(frozen=True)
class Minute30DownloadChoice:
    mode: Literal["example_pool", "all_shsz", "none"] = "example_pool"
    lookback_years: int = 1


EXAMPLE_POOL_30M: tuple[str, ...] = (
    "600000.SH", "600009.SH", "600016.SH", "600028.SH", "600030.SH",
    "600036.SH", "600048.SH", "600050.SH", "600104.SH", "600276.SH",
    "600309.SH", "600519.SH", "600585.SH", "600690.SH", "600887.SH",
    "601012.SH", "601088.SH", "601166.SH", "601318.SH", "601398.SH",
    "000001.SZ", "000002.SZ", "000063.SZ", "000333.SZ", "000338.SZ",
    "000651.SZ", "000725.SZ", "000858.SZ", "002415.SZ", "002594.SZ",
)
```

- 名单在本规格固定（30 只沪深主板/创业板大市值、流动性好、BaoStock 30 分钟覆盖稳定的标的），`v0.5-003` 的 `LightGBM30mStrategy` 默认池直接引用同一常量 `quantide.data.datasets.example_pool.EXAMPLE_POOL_30M`，避免双向依赖与两处漂移。
- 名单变更属于样本/示例范围变更：需同步更新样本集与 `v0.5-003` 的默认参数快照，并记录在 DECISIONS。
- `provider enable` 的 `--dataset` 与 `--interval` 必须一致：`bars:1d`/`bars:30m` 的 `--interval` 分别只能是 `1d`/`30m`；其它数据集的 `--interval` 只能是 `-`，不一致时报参数错误（退出码 `2`）。
- `example_pool`：按名单下载最近 1 年。
- `all_shsz`：后台任务，展示 BaoStock 剩余预算、进度与预计耗时；支持增量续传；提示北交所不在覆盖内。
- `none`：不下载，保留补齐入口。

## 8. 样本集 manifest 契约

```json
{
  "sample_version": "v1",
  "generated_at": "2026-11-24",
  "datasets": {
    "calendar": {"file": "calendar.parquet", "sha256": "...", "rows": 240, "start": "2016-01-04", "end": "2025-11-14"},
    "bars:1d": {"file": "bars_1d.parquet", "sha256": "...", "rows": 3200, "start": "2023-01-03", "end": "2025-11-14"},
    "bars:30m": {"file": "bars_30m.parquet", "sha256": "...", "rows": 1200, "start": "2023-01-03", "end": "2025-11-14"}
  },
  "cases": {
    "recent": ["ex_dividend", "st_on", "st_off", "limit_20pct", "limit_30pct", "ipo_first_day", "suspended", "resumed", "holiday_edge", "listed", "delisted", "delisting_period", "lunch_edge"],
    "history": ["circuit_breaker_2016", "chinext_20pct_2020", "delisted", "renamed"],
    "security_history": ["rename", "code_change", "suspended_listing"]
  }
}
```

- `datasets` 的键用规范数据集 ID（`bars:1d`），与 §1.1 一致；文件名可自行命名，键不变。

- `millionaire sample install` 逐文件校验 `sha256` 与行数后复制。
- manifest 自身纳入指纹；`sample_version` 变化即 `STALE`。

## 9. 策略数据集声明与消费侧校验（对应 FR-5214）

```python
class BaseStrategy:
    #: Dataset IDs from v0.5-002 this strategy needs at run time.
    REQUIRED_DATASETS: tuple[DatasetId, ...] = ()
```

- `REQUIRED_DATASETS` 使用本规格的数据集 ID；`v0.5-003` 的 30 分钟策略声明 `("bars:1d", "bars:30m", ...)`。
- 回测/研究启动前校验：每个 `REQUIRED_DATASETS` 项必须（a）有启用的 Provider 覆盖策略涉及的市场，且（b）本地存储有覆盖。缺失时拒绝运行并输出 `missing_dataset` 诊断与补齐命令。
- 系统级核心完整性单独检查：六项核心数据集是否有启用 Provider + 本地数据；缺项列出但不阻断只用到子集的策略。
- 市场路由：按 `market_for_asset(asset)` 解析市场，取 `enabled["<dataset>|<market>|<interval>"]`；键不存在时立即失败并指出市场，不静默改源、不跳过证券。

## 10. `LimitPriceStore` 与历史限价衔接（对应 FR-5215.5）

- 当日早晨限价（`data/limit_price/`）与历史限价（日线分区列）使用**同一** schema：`date, asset, up_limit, down_limit, status, limit_type, source`。
- 无权威限价时写 `up_limit=NULL, down_limit=NULL, status="not_applicable"`（确实无涨跌停限制）或 `status="unpublished"`（尚未发布），不再写 `0.0`。
- 读取顺序沿用既有实现：历史限价优先，缺当日时用 `LimitPriceStore` 的当日早晨值；两者都缺时返回 `NULL` 且 `status` 表明原因。`source` 记录 `"history"`/`"premarket"`。

## 11. 工作台 `artifact_kind` 会话与工具契约（对应 FR-5207）

- 会话记录增加 `artifact_kind: Literal["factor", "data_provider"]`，创建时确定，同一会话不可切换。
- `data_provider` 工具集（OpenAI 兼容 tool calling）与安全约束与 spec FR-5207 一致：`write_provider_plugin` 只写 `provider_dir` 直接子级；`run_provider_wind_tunnel`/`register_provider`/`sync_provider_sample` 复用本文件 §2–§4 的服务层函数，不复制业务逻辑。
- token 经沙箱环境变量注入；模型上下文只见变量名；单轮工具调用步数上限沿用 `v0.5-001`（默认 ≤ 12）。
