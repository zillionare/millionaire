# v0.5 遗留事项收尾 — 接口契约（Interfaces）

- **Spec ID**：`v0.6-002-v05-carryover`
- **状态**：`Draft for implementation`（2026-12-03 维护者确认转入实现）。模块路径与字段名为建议契约，实现时仍可调整命名，但第 8 节"未决的实现选择"须在开工前定稿；语义不得回退。
- **关联**：[主规格](spec.md)、[用户故事](story.md)、[验收标准](acceptance.md)。

## 1. FR-6001/FR-6002：30m `cheat_on_close` 与跨周期因子的决策时点规则

复用 `quantide/strategies/example/_ml_intraday.py::daily_source_day` 与 `quantide/service/backtest_options.py::resolve_execution_for_interval` 的既有规则函数，不新造一套平行逻辑：

```python
def daily_source_day(
    slot_time: datetime,
    *,
    execution_mode: str,
    calendar: Any = None,
) -> date: ...
```

本 Spec 要求的改动：
- 移除 `backtest_options.py` 中对 `_interval_of(...)=="30m"` 且 `cheat_on_close` 的硬性 `raise ValueError`（当前在 N-1 修复中加入）。
- `daily_source_day` 的"最后槛位 + cheat_on_close"分支需要同时覆盖 30m 自身的 forming bar（不仅是 1d 的）；新增参数或重载以区分"当日 30m forming bar 是否可读"与"当日 1d forming bar 是否可读"，两者在设计评审中可能有不同的安全结论。
- `cheat_on_close` 的历史回测侧使用该 bar 的最终收盘价；仿真与实盘侧使用收盘前 n 分钟的 forming bar。回测无需重建历史 n 分钟快照；实时侧不可读未来行情。`next_open` 各模式统一使用已闭合 bar 并在下一可交易开盘下单（维护者 2026-12-03 定案）。

## 2. FR-6002：1M 预设接口

```python
class LightGBM1MStrategy(BaseStrategy):
    SUPPORTS_FEATURE_SELECTION: bool = True  # 新增
    DEFAULT_FEATURES: tuple[str, ...] = (...)  # 新增，现状月度固定特征列表
```

`factor_presets.py::validate_preset` 新增检查：

```python
def validate_preset(..., strategy_id: str, features: list[str] | None, ...) -> FactorPreset:
    strategy_cls = _strategy_class(strategy_id)
    if features and not getattr(strategy_cls, "SUPPORTS_FEATURE_SELECTION", False):
        raise ValueError(f"{strategy_id} 不支持自选因子，预设无法保存特征列表")
    ...
```

## 3. FR-6004：内置 30m 因子插件化

新增（或扩展现有）插件声明，建议路径 `quantide/factors/minute_factors.py` 内直接产出 `FactorPlugin` 实例，供 `discover_factor_plugins` 扫描：

```python
MINUTE_FACTOR_PLUGINS: tuple[FactorPlugin, ...] = (
    FactorPlugin(factor_id="m30_open_return", bar_interval="30m", compute=..., source_hash=...),
    # ... 其余 4 个
)
```

具体是否需要落盘为独立 `.py` 文件（供热更新/篡改检测复用现有插件生命周期），还是作为内置注册表的特殊分支处理，留给实现阶段决定，但必须保证：
- `factor_wind_tunnel_badge(factor_id)` 对这 5 个因子可调用且不抛错。
- 现有 `quantide/factors/registry.py::_failed_wind_tunnel_ids` 的查询路径能正确识别这 5 个因子的状态。

## 4. FR-6005：Provider 独立进程样本对照

建议扩展 `quantide/service/process_runner.py` 现有的隔离子进程机制，新增一个"比对专用"调用：

```python
def run_sample_comparison(
    provider_output_path: str,  # Provider 子进程产出的结构化数据文件路径
    dataset: str,
    *,
    timeout: float = ...,
) -> ComparisonOutcome: ...
```

约束：
- `run_sample_comparison` 所在的进程/会话不 import Provider 模块本身，只读取其产出的数据文件。
- 现有 Provider 子进程（`run_provider_check` 等）的产出格式需要能被 `run_sample_comparison` 消费，避免为了对照新增一套不兼容的序列化格式。

2026-12-04 接口复核：采用既有隔离执行器启动独立的产出进程和对照进程。父进程显式列出本次预期请求，分配临时工件位置；每个完整请求（含 dataset、market、interval 和窗口）有唯一键。对照侧按键核对请求全集，遗漏或重复分片不能记 PASS；不接受由插件指定的任意输入路径。沿用既有 JSON/IPC 数据传输，限定合计字节、行数与总耗时。样本读取与比较只在对照子进程，Provider 只在产出子进程加载。正常行为测试在 Provider 执行结束后和对照结束后分别记录模块边界及 PID。此约束是应用层的职能隔离，不是操作系统安全沙箱。性能数值仍需在正式链上实测，不将原型冷启动时间作为发行承诺。

## 5. FR-6007：独立开发启动脚本

建议新文件 `scripts/dev_stub_server.py`（或 `tests/support/dev_stub_server.py`，取决于是否需要 import 测试 fixture）：

```python
def main() -> None:
    """启动本地 gateway stub + Tushare fixture 替换后，再启动真实 Web 服务。"""
    ...
```

移除项：
- `quantide/config/dev_stubs.py` 全文件。
- `quantide/data/models/stocks.py` 中 `dev_stubs_enabled()` 判断分支（及其余约 6 处同类分支，实现时需要全文 grep 确认数量）。
- `quantide/cli.py` 的 `--stub` 参数（或改为 `exec` 新脚本，二选一需在实现 PR 中写明选择理由）。

## 6. FR-6009：报告截断异常收紧

```python
# quantide/service/strategy_reports.py::_protected_fingerprints
try:
    from quantide.service.strategy_runtime import strategy_runtime_manager
    ...
except ImportError:
    pass
except Exception:
    logger.warning("保护运行时指纹失败: {}", exc)  # 新增日志，不静默
```

## 7. FR-6010：因子选择器页面降级

```python
# quantide/web/components/factor_picker.py::_factor_choice
def _factor_choice(name: str) -> FT:
    try:
        badge = factor_wind_tunnel_badge(name)
    except Exception as exc:
        return _corrupted_badge_placeholder(name, reason=str(exc))
    ...
```

门禁路径（`resolve_feature_selection`）不做此降级，保持失败即拒绝。

## FR-6013 停牌信号评估结论（2026-12-04）

本版保持现有撮合、选股和快照校验规则。固定 v2 样本中，日线 2977 行有 67 行标记停牌、30m 352 行有 16 行标记停牌，两个周期的标记集合分别与零成交量集合完全相同。这是样本结论，不证明零量等于所有市场的官方停牌。Tushare 日线映射从零量推导标记；BaoStock 的分钟行与缺失交易日的 `tradestatus` 是不同信号。继续保留显式表对“缺行因停牌还是数据缺口”的作用；对有 bar 的正成交量与停牌标记矛盾，快照校验拒绝输入，不改写成交量。当前签名重放帧不携带 `price_status`，不同步修改回测/仿真会造成分叉。若引入当时可见、覆盖范围明确、能提供独立停牌信息的新数据源，再评估其交易语义。

独立复验：样本统计、正量冲突拒绝、重放列契约及校验/快照/一致性 53 项通过。证据：`/private/tmp/millionaire/64ee9db29116/fr6013-independent.IchkLy/`。按规格关闭评估项，不计编号 AC。

## 8. 未决的实现选择（需 Review 定稿）

1. FR-6001 的"30m forming bar 可见性"与"1d forming bar 可见性"是否需要在 `daily_source_day` 签名中拆成两个独立布尔返回值，还是用一个结构体表达。
2. FR-6005 的独立进程对照是否复用 `process_runner.py` 现有的子进程池，还是新建一套；性能预算（每次检查允许的额外耗时）需要维护者给出上限。

FR-6007 的 CLI 选择已定：移除生产 `millionaire --stub`，源码 checkout 的开发验证改用 `python scripts/dev_stub_server.py`。这样 wheel 和原生安装运行时无需导入仓库内的 `scripts/` 或 `tests/`。该选择需以最终联合回归验证。
