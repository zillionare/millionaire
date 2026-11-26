# 多周期机器学习策略与 AI 策略工坊 — 接口契约（Interfaces）

- 状态：`Draft for implementation`，与[主规格](spec.md)同步演进。
- 关联：[用户故事](story.md)、[主规格](spec.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。

## 1. 策略契约（对应 FR-5301、FR-5310 S1）

```python
class BaseStrategy:
    STRATEGY_ID: str          # 类名，如 LightGBM1DStrategy（D-23）
    VERSION: str              # semver
    DISPLAY_NAME: str
    BAR_INTERVAL: Literal["1d", "30m", "1M"]
    PARAMS: dict[str, Any]
    REQUIRED_DATASETS: tuple[DatasetId, ...]   # v0.5-002 数据集 ID
```

- 只通过 `get_bars(..., include_forming_bar=False)` 取数，只通过 Broker 下单。
- 不访问网络、不读系统时间、不绕过框架直接读写数据存储。
- 内置三策略的 ID 与周期固定为 `LightGBM1DStrategy`/`1d`、`LightGBM30mStrategy`/`30m`、`LightGBM1MStrategy`/`1M`（2026-11-25 维护者修订，见 D-23）。

## 2. 标签与执行契约（对应 FR-5304、FR-5305、FR-5309）

标签分两类，不共用一个 spec：

```python
@dataclass(frozen=True)
class ReturnLabelSpec:
    """30m and 1d: a per-asset forward return."""

    entry: Literal["next_bar_open", "next_day_first_bar_open"] = "next_bar_open"
    exit: Literal["next_trading_day_first_bar_open"] = "next_trading_day_first_bar_open"

    @property
    def formula(self) -> str:
        return "exit_open / entry_open - 1"


@dataclass(frozen=True)
class CrossSectionRankLabelSpec:
    """1M: next-month cross-sectional rank of the forward return."""

    entry: Literal["next_month_first_open"] = "next_month_first_open"
    exit: Literal["month_after_next_first_open"] = "month_after_next_first_open"
    transform: Literal["cs_rank"] = "cs_rank"

    @property
    def formula(self) -> str:
        return "rank(exit_open / entry_open - 1) within the signal month's eligible pool"
```

- 30m/1d 用 `ReturnLabelSpec`；1M 用 `CrossSectionRankLabelSpec`。两者的字段名都叫 `entry`/`exit`（无下划线后缀）。

- 入场：信号 bar 的下一根 bar 开盘；15:00 槽位顺延到下一交易日首根。
- 退出：入场日的下一交易日首根 30 分钟 bar 开盘。
- 退出日无 bar → 标签 `null`，不顺延。
- 标签定义（spec 类型与全部字段）写入预设与策略指纹；两类 spec 互不替代。

执行侧对齐：

| 阶段 | 时点 | 依据 |
| --- | --- | --- |
| 决策 | 每根闭合 30m bar 收盘 | 该槽位截面排名 |
| 卖出意图（跨日） | 上一交易日 15:00 收盘 | 排名掉出 top-k |
| 卖出成交（跨日） | 次日首根 bar 开盘 | 成交时点 `avail` 判定 |
| 卖出意图（当日） | 当日某闭合槽位收盘 | 当日排名掉出 top-k |
| 卖出成交（当日） | 该槽位的下一根 bar 开盘 | 成交时点 `avail`；当日买入的仓位 `avail=0`，不发单 |
| 买入成交 | 信号 bar 的下一根 bar 开盘 | 涨停不可成交 |

## 3. 跨周期因子注册契约（对应 FR-5309）

```python
CROSS_INTERVAL_SAMPLING: dict[str, dict[str, str]] = {
    "1d": {"1d": "same_bar"},
    "30m": {"30m": "same_bar", "1d": "previous_day_close"},
    "1M": {"1M": "same_bar", "1d": "month_end_close"},
}
```

- `previous_day_close`：d 日收盘值从 d+1 日首根 bar 起可用。
- `month_end_close`：取已闭合月份最后一个交易日收盘值；残月不参与。
- 粗周期策略引用细周期因子（如 `30m` 用于 `1d`）时，注册直接拒绝并说明原因。
- 所选因子、来源周期与采样规则写入 `FactorPreset` 并纳入指纹。
- **2026-11-26 维护者修订，见 D-39/D-40**：`previous_day_close` 的“前一交易日”按交易所日历取（`bar_access.previous_session`），不从数据帧推断；唯一例外是 `cheat_on_close` 下最后一个槽位在收盘前 n 分钟（D-47）决策时可用 d 日的 forming bar（30m 与 1d forming bar 都可用）。训练与推理调用同一规则函数。`30m`/`1M` 可引用 `1d`，`1d` 引用 `30m` 仍拒绝。

## 4. 策略风洞报告契约（对应 FR-5310）

```python
@dataclass(frozen=True)
class StrategyCheck:
    check_id: str            # "S1.contract" / "S2.smoke" / "S3.future" / "S4.account" / "S5.determinism"
    required: bool
    status: Literal["PASS", "FAIL", "INCONCLUSIVE", "WARN", "NOT_APPLICABLE"]
    message: str
    first_difference: dict[str, Any] | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StrategyWindTunnelReport:
    run_id: str | None             # None only for UNVERIFIED
    strategy_id: str
    preset_id: str | None          # which preset/params the verdict covers
    start: str
    end: str
    fingerprint: str
    status: Literal["PASS", "FAIL", "INCONCLUSIVE", "STALE", "UNVERIFIED"]
    checks: tuple[StrategyCheck, ...]   # empty only for UNVERIFIED
    first_difference: dict[str, Any] | None
    generated_at: str | None       # None only for UNVERIFIED
```

- `preset_id` 与 `start`/`end` 是判定的组成部分：同一策略在不同预设或不同区间上有各自的徽章，不能互相顶替。

判定：

| 情形 | 状态 |
| --- | --- |
| 全部 required 检查 `PASS` | `PASS` |
| 任一 required 检查 `FAIL`（含成交时点超卖、截断点前信号变化） | `FAIL` |
| 冒烟回测零成交 | `INCONCLUSIVE` |
| 预算/超时/数据不足 | `INCONCLUSIVE` |
| 源码/参数/数据/检查版本变化 | `STALE` |
| 从未检查（该 preset + 区间） | `UNVERIFIED` |

聚合规则（与数据风洞一致）：任一 required `FAIL` → `FAIL`；否则任一 required 为 `INCONCLUSIVE`/`NOT_APPLICABLE` → `INCONCLUSIVE`；`WARN` 不降级，只记入报告；全部 required `PASS` → `PASS`。

**仿真门禁**：`strategy_wind_tunnel_badge(strategy_id, preset_id=..., start=..., end=...)` 必须为 `PASS` 才允许转入仿真；`FAIL`/`INCONCLUSIVE`/`STALE`/`UNVERIFIED` 一律拒绝，并给出“先跑 `millionaire strategy check`”的入口。

## 5. 策略指纹

```text
fingerprint = sha256(canonical_json({
    source_hash, params_hash, required_datasets, data_hash, checker_version,
    feature_ids, feature_intervals, label_spec, alignment_rules, preset_id, start, end
}))
```

- `params_hash` 覆盖 `PARAMS` 与预设中的策略超参。
- `feature_ids`/`feature_intervals`/`label_spec`/`alignment_rules` 显式纳入，因此换因子、换标签或换跨周期对齐都会让旧 `PASS` 失效。
- `data_hash` 覆盖策略所需数据集在回测区间内的数据签名。
- 任一变化 → 旧结论 `STALE`。

## 6. 策略 CLI 契约（对应 FR-5312）

```text
millionaire strategy list [--json]
millionaire strategy init <strategy_id> --template <name> [--dir PATH] [--json]
millionaire strategy check <strategy_id_or_path> [--preset <id>] [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--json]
millionaire backtest run --strategy <id> [--preset <id>] --start YYYY-MM-DD --end YYYY-MM-DD [--json]
```

- 模板名：`lightgbm_1d`、`lightgbm_30m`、`lightgbm_1m`、`monthly_ma`、`rule_30m`、`rule_rotation`。
- `strategy check` 输出沿用稳定信封，`data` 含 `strategy_id`、`fingerprint`、`checks`、`first_difference`。
- 退出码：
  - `0`：`PASS`，或 `init`/`list`/`backtest run` 正常完成；
  - `2`：参数、路径或声明错误（含模板名未知、`strategy_id` 非法、`--start/--end` 缺失）；
  - `3`：`strategy check` 的风洞 `FAIL`（含 S1 契约检查失败——契约失败是风洞结论，不是参数错误）；
  - `4`：`strategy check` 的 `INCONCLUSIVE`/`STALE`/`UNVERIFIED`，以及 `backtest run` 因所需数据集未就绪被拒。
- `backtest run` 在策略非 `PASS` 时**仍以 `0` 完成回测**，但 JSON 的 `data.badge_status` 与报告页必须标注该状态；这不改变仿真门禁。

## 7. 工坊 `artifact_kind = strategy` 工具集（对应 FR-5311）

| 工具名 | 输入 | 约束 |
| --- | --- | --- |
| `write_strategy_plugin` | `{"strategy_id": str, "code": str}` | 仅写 `strategy_dir` 直接子级 `<strategy_id>.py`；拒绝 `..`、绝对路径、软链逃逸、内置 ID 覆盖 |
| `run_strategy_wind_tunnel` | `{"strategy_id": str, "preset_id": str \| None, "start": str, "end": str}` | 受控子进程执行 S1–S5，返回状态与首个差异 |
| `run_strategy_backtest` | `{"strategy_id": str, "start": str, "end": str}` | 复用 `backtest run`，非 `PASS` 允许运行但报告标注徽章 |

- 修复上限 3 轮；不得修改检查阈值；单轮工具步数上限沿用 12。

## 8. 模板契约（对应 FR-5311.2）

| 模板 | 周期 | 说明 |
| --- | --- | --- |
| `lightgbm_1d` | `1d` | 内置日线 ML 策略骨架（引用 `LightGBM1DStrategy`） |
| `lightgbm_30m` | `30m` | 内置 30 分钟 ML 策略骨架（引用 `LightGBM30mStrategy`） |
| `lightgbm_1m` | `1M` | 内置月线 ML 策略骨架（引用 `LightGBM1MStrategy`） |
| `monthly_ma` | `1M` | 3/12 月均线（已有 `MonthlyMAStrategy`） |
| `rule_30m` | `30m` | 由原 30 分钟均线择时改写的规则型模板 |
| `rule_rotation` | `1d` | 规则型多标的轮动（新增） |

- 所有模板产出的策略走同一 S1–S5，不享受豁免。
- 本节是**模板名**（`strategy init --template ...` 的取值），与策略的 `STRATEGY_ID` 是两层命名：模板名保持 snake_case，`STRATEGY_ID` 用类名（D-23，2026-11-25 维护者修订）。

## 9. 预设扩展（对应 FR-5309、FR-5303）

`FactorPreset` 新增字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `bar_interval` | `"1d" \| "30m" \| "1M"` | 与策略一致 |
| `feature_intervals` | `dict[str, str]` | 因子 ID → 来源周期 |
| `label_spec` | `MinuteLabelSpec \| null` | 30m/1M 的标签定义 |
| `top_k` | `int` | 截面选股数 |
| `train_window_bars` | `int` | 以 bar 计的训练窗口 |
| `embargo_bars` | `int` | 训练与决策之间的隔离带，默认 1 |

- 预设加载时校验因子存在性与周期可达性（`CROSS_INTERVAL_SAMPLING`）；引用不存在的因子或不可达的跨周期组合时明确报错，不静默剔除。

## 10. 30 分钟内置因子契约

| 因子 ID | 公式 | 预热 | 说明 |
| --- | --- | --- | --- |
| `m30_open_return` | `close / first_open_of_day − 1` | 0 | 当日首根 open 为锚 |
| `m30_vwap_dev` | `close / vwap − 1`，`vwap = cumsum(amount) / cumsum(volume)` | 0 | `volume=0` 时 `vwap` 为 `null` |
| `m30_volume_ratio` | `volume / mean(volume[-N:-1])`，默认 `N=8` | 8 | 分母为 0 时为 `null` |
| `m30_realized_vol` | 当日已闭合 bar 对数收益的样本标准差 | 1 | 不足 2 根时为 `null` |
| `m30_limit_distance` | `(up_limit − close) / close` | 0 | `up_limit` 缺失时为 `null` |

- 五个因子都声明 `bar_interval="30m"`，必须通过因子风洞 `30m` 路径。
- 全部按 `asset` 分组计算，跨证券不串算；不使用未来 bar。
- `m30_limit_distance` 读取当日 `limit_price`，缺失时返回 `null` 而不是用百分比推算。
