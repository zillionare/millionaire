# 多周期机器学习策略与 AI 策略工坊 — 测试与门禁计划（Test Plan）

- 状态：`Draft for implementation`。
- 关联：[主规格](spec.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)。

## 1. 测试分层与职责

| 层次 | 目录与运行约束 | 覆盖目标与核心证据 |
| --- | --- | --- |
| **L1 独立手算 Oracle** | `tests/ground_truth/`，纯离线，禁止调用生产标签/风洞函数构造期望值 | 30 分钟 T+1 标签（入场次根开盘、退出次日首根开盘）、`avail` 成交时点判定、月线 `cs_rank` 区间、跨周期 `previous_day_close`/`month_end_close` 对齐（对应 `AC-5305/5308/5311/5312/5314/5315`） |
| **L2 模块单测** | `tests/unit/quantide/strategies/`，`tmp_path` 隔离，`--disable-socket` | 三策略命名与 `BAR_INTERVAL`、8 槽位决策、forming bar 不触发、top-k 截面、标签 `null` 不顺延、purge/embargo、跨周期拒绝、预设字段与指纹、`artifact_kind=strategy`（对应 `AC-5301/5302/5303/5304/5306/5307/5313/5315/5319`） |
| **L3 策略风洞与仿真门禁** | `tests/unit/quantide/audit/` + `tests/e2e/` | S1 静态检查、S2 零成交 `INCONCLUSIVE`、S3 截断扰动逐位一致、S4 超卖 `FAIL` 与账户守恒、S5 确定性、五态徽章与仿真硬门禁（对应 `AC-5309/5310/5316/5317/5318`） |
| **L4 关键变异** | `quantide/audit/mutations.py` / `dataset_mutations.py` 扩展 | 植入“标签用日内往返”“卖出用决策时点 avail”“forming bar 参与决策”“日线因子当日对齐”“月线标签跨月池化”“仿真门禁只阻断 FAIL”“退出日顺延”等变异，验证 100% 被杀死（对应 `AC-5305/5306/5308/5311/5314/5318`） |
| **L3b 实战与运行契约** | `tests/e2e/` + `tests/unit/quantide/strategies/` | 三策略默认配置风洞 `PASS` 与 Shadow-Run 对照、30m 进程强杀重启幂等、回测/仿真逐笔一致、跨周期消融与 SHAP、耗时预算（对应 `AC-5322/5324/5325/5326/5327`） |
| **L5 CLI/Skill/文档与布局门禁** | `tests/quality/` + 外部构建产物 | `strategy init/check/list`、`backtest run` 的 `--json` schema 与退出码、Skill 命令一致性、`mkdocs build --strict`、`--check-layout`、`git diff --check`（对应 `AC-5320/5321`） |

## 2. 核心金标准小样本设计

1. **30 分钟 T+1 标签 3×3×8 表**：3 只股票 × 3 个交易日 × 每日 8 根闭合 bar。
   - 信号 bar 收盘 → 次根开盘入场（15:00 顺延到次日首根）；
   - 入场日下一交易日首根 bar 开盘退出；
   - 手算 `exit_open / entry_open − 1`，逐位核对。
   - 含一只股票在退出日无 bar，期望标签为 `null`。
2. **可卖数量成交时点账本**：Day1 14:30 买入、15:00 发出卖出意图、Day2 10:00 开盘成交。手算 Day2 10:00 的 `avail`（= Day1 持仓，T+1 已解锁）充足，卖出成功；对照“用决策时点 avail 判定”的错误实现，后者在 Day1 15:00 看到 `avail=0` 而拒卖，与期望不符。
3. **跨周期对齐 4×5 表**：4 个交易日 × 5 个 30m bar，日线因子 d 收盘值只在 d+1 起的 bar 上出现；`null` 掩码逐位核对。
4. **月线标签 4 个月表**：月末决策、下月首日开盘入场、再下月首日开盘退出；手算 `cs_rank`（含并列平均秩）；残月（数据不足一月）不参与。
5. **purge/embargo 表**：标签持有期 = 1 个交易日，决策时点 t0 的训练集不得包含退出时点 ≥ t0 的样本；加 embargo 后边界样本被排除。

## 3. 关键变异清单（L4）

- `MUT-5301（日内往返标签）`：用当日 high−low 或当日开盘到收盘做标签，必须被 `AC-5305/5306` 杀死。
- `MUT-5302（决策时点 avail）`：卖出用信号时点的 `avail` 判定。该变异在 Day1 15:00 看到 `avail=0` 而不发单，因此**不触发 S4 超卖**，必须由 `AC-5308` 的手算账本杀死（期望卖出成功，变异体不发单）。
- `MUT-5303（forming bar 参与决策）`：`include_forming_bar=True`，必须被 `AC-5303` 杀死。
- `MUT-5304（日线因子当日对齐）`：d 日因子用于 d 日盘中，必须被 `AC-5311` 的 S3 杀死。
- `MUT-5305（月线跨月池化）`：`cs_rank` 跨月池化排名，必须被 `AC-5314` 杀死。
- `MUT-5306（仿真门禁只看 FAIL）`：把仿真门禁放宽成“只阻断 FAIL”，必须被 `AC-5318` 杀死。
- `MUT-5307（标签不顺延规则被绕过）`：退出日无 bar 时顺延到下一存在 bar，必须被 `AC-5306` 杀死。

## 4. 验证命令

```bash
PY=.venv/bin/python
ART=$($PY -m scripts.artifact_paths)

$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/ground_truth tests/unit tests/quality \
  --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost \
  --junitxml="$ART/junit-unit.xml"

$PY -m scripts.artifact_paths --run $PY -m scripts.check_quality
$PY -m scripts.artifact_paths --run $PY -m mypy quantide
$PY -m scripts.artifact_paths --run .venv/bin/mkdocs build --strict --site-dir "$ART/site"
$PY -m scripts.artifact_paths --check-layout
git --no-pager status --short
git --no-pager diff --check
```

## 5. 反例与边界

- 零成交回测：合法策略在样本区间内零成交 → S2 `INCONCLUSIVE`，不是 `PASS`。
- 截断扰动：截断点之后的数据置零/极端/随机后，截断点之前的信号与订单逐位不变；任一变化 → S3 `FAIL`。
- 超卖：成交时点 `avail` 不足的卖单 → S4 `FAIL`，不允许“Broker 会拒单”兜底。
- 改名残留：`quantide/` 与 `skills/` 中出现旧类名即 `AC-5302` 失败。
- 指纹：改策略源码、参数或所需数据任一 → 徽章 `STALE`，仿真入口关闭。
- 跨周期拒绝：`1d` 策略引用 `30m` 因子 → 注册报错，不静默降级为同周期。
- 日内往返标签：`AC-5306` 用标签 oracle 直接对拍，不依赖风洞能否推断；构造含隔夜跳空的样本，使两种标签数值不同。
- 徽章入参：同一策略在两个预设/两个区间上各有独立徽章，换预设不会复用旧 `PASS`。
- 计时预算：默认池单槽位 p95 ≤ 5 秒为验收口径；慢机器上以相对基线（同机空跑）2 倍为上限，并在报告中记录实测值。
