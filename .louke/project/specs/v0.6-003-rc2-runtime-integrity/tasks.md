# RC2 修复任务与准出

按依赖分批验收。勾选只表示对应回归通过，不代表版本可发布。详细反例与验收见[审查报告](../../reviews/2026-12-13/RC2-RELEASE-REVIEW.md)。

## 1 · 账户与开盘

- [x] P0-01 挂单冻结剩余可卖量、成交二次校验；覆盖部分成交、取消、重启及历史超卖只读核查。
- [x] P0-04 正式句柄资产、日结、查成交和幂等对账；次日恢复/首帧不成交昨日单。
- [x] P1-01 统一上海时钟，验证三时区、午休、延迟快照、重启。
- [x] P1-02 显式 SDK 凭据，验证两配置不写入或覆盖 tk.csv。
- [x] P0-02 共享行情订阅（池子、持仓、意图、委托），启停恢复与首槽；部署诊断区分无源、缺订阅和待报价。
- [x] P0-03 依赖 02/04，按 [开盘契约](spec.md) 验证三源、冷启动、迟到、重复、过期、重启、空结果与订单持久化。
- [x] P1-03 累计量去重，覆盖乱序、跨日、重启和部分成交。

## 2 · 伴行一致性

- [x] P0-05 日线延迟就绪后顺序重放，成交、状态、进度一致提交；缺口补录、中断重跑；月线不进入日线伴行。
- [x] P0-06A 依赖 P0-02 与 P1-01，30m 首槽订阅、行情时间分桶、缺槽拒绝沿用旧信号，八槽仅回放闭合 bar。
- [x] P0-06B 独立模型与重训水位，32 槽连续和重启两组逐槽核对排名、成交、账本。
- [x] P1-04 匹配回测和仿真 tick 圆整、限价与滑点。
- [x] P1-05 依据可靠因子/事件处理持仓变化，缺证据标注不可比，不按价格猜测拆股。
- [x] P1-06 关闭后重新挂载保持关闭，超过 500 条取最新完整日期、最新值正确。

## 3 · 准出（未通过前不发版）

- [x] 文档与 UI：新装边界、备份范围、恢复、模型假设、实盘范围、准入与回测证书区别。
- [x] 两交易日日线断网链路：真实行情总线、定时回调、订单和持仓、日终、迟到的日线、影子重放与 SQLite 净值；新增 `e2e + release_gate + e2e_paper` 节点。
本轮按以下六组跟进，详见[本机候选证据及手验清单](../../reviews/2026-12-13/RC2-PREOPEN-ACCEPTANCE.md)。正式发布另需负责人手验确认。

1. [x] 跨进程重启、回滚与浏览器联查：两天 16 槽、32 个模型摘要、8 条成交；内置机器学习策略另做 32 槽逐项重启对照。
2. [x] 0.6.1 全量断网单测、覆盖率与 JUnit 结果校验（8504 通过，84.62%）。
3. [x] 0.6.1 七策略数值认证、生产质量、类型、门禁反例、文档严格构建。
4. [x] 0.6.1 wheel / sdist 内容、仓外安装冒烟、v0.5 有效矩阵 79/79 与发布验收门禁（459 通过）。
5. [ ] 三平台 CI 与原生安装全生命周期、获准环境下严格历史源预检、交易时段观察。Tushare 实时只做模拟单测。本地临时安装前缀的 64 项恢复和升级检查不能替代此项。
6. [x] 只读核对远端及既有标签；本地使用未见占用的 0.6.1 候选，未移动标签、推送、发布或部署。发布前需复核。

## 2026-12-13 · Codex 本机验证记录

审查时为 `370a712`，本轮在合并后 `main@ffddda2` 工作区修改。以下是新结果，不能与历史审查中的验收数相加。macOS / Python 3.13.14，独立临时 HOME、配置和数据目录，pytest 禁用外网，只放行本机回环与 Unix socket。未调用 Tushare 实时服务；文档字段与合成样本不能证明某个账户或上游在 09:25 一定有报价。

| 任务 | 可重复证据（源码相对路径） | 判断依据 |
| --- | --- | --- |
| P0-01/04、P1-03 | `tests/unit/quantide/service/test_rc2_opening.py`、`test_recovery_contract.py`、`test_paper_reservation_timing.py` | 同一累计帧不重复供量；卖单部分成交后重载、拒绝再次占用、撤销释放、隔夜终止；正式句柄能查成交和核对受理结果。`scripts/audit_paper_positions.py` 只读筛查已关闭备份，不推断历史一定违规。 |
| P0-02/03、P1-01/02 | `test_rc2_opening.py`、`tests/unit/quantide/data/fetchers/test_tushare_realtime.py` | 腾讯字段解析、模拟 rt_k/stk_limit 和扩展发布，09:25 与延迟 6 分钟两组；开盘 10、最新 10.50、上限 11、零滑点时万元买入按上限估量 900 股、按 10 元成交。另测三时区桶、订阅生命周期、无效证据、普通订单隔离、空委托、双凭据与 tk.csv。 |
| P0-05、P1-04/05/06 | `tests/unit/quantide/service/test_rc2_shadow.py`、`tests/e2e/paper/test_rc2_daily_open.py` | 日线缺失不推进，注入写入中断后事务回滚，重新运行保留唯一开盘成交；月线不调度日线影子；分位圆整、双端复权比、缺证据提示、260 日对照。 |
| P0-06A/B | `test_rc2_opening.py`、`tests/unit/quantide/service/test_shadow_30m_ml.py` | 首槽按行情时间，旧槽不下单。固定 32 槽、重训间隔 16：连续回放、24+8 重启回放均仅成功训练 1 次，训练时刻、每槽候选和目标、现金、持仓、逐笔成交、净值相同。 |

- 断网相关单测一轮 **848 通过**；在补充场景、加强逐槽断言后复跑专项 **44 通过**（与前者重叠）。仿真 `release_gate` **2 通过**。三份 JUnit 均通过 `scripts.check_test_results`，没有跳过或预期失败。
- 全生产质量门禁（592 文件）、MyPy（565 文件）、MkDocs 严格构建、七个内置策略独立数值认证、布局和差异空白校验通过。原始报告仅在仓外临时产物目录。
- 复跑：先按 `AGENTS.md` 建立仓外隔离目录，通过 `python -m scripts.artifact_paths --run` 执行下列命令。不要使用正式账户或生产行情目录。

```sh
python -m pytest tests/unit/quantide/service/test_rc2_*.py tests/unit/quantide/service/test_shadow_30m_ml.py tests/unit/quantide/data/fetchers/test_tushare_realtime.py --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost
python -m pytest tests/e2e/paper -m 'e2e and release_gate and not private_only and not e2e_live_smoke' --strict-markers --runxfail --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost
python -I -B tests/certification/check_strategies.py
```

后续注意：日线开盘遇到数据延迟，重试由会话 tick 驱动，按实际处理时间记账；受理不等于已全部成交。带时间的实时快照用累计量，旧的无时间回放接口保留增量语义。交易日历须覆盖目标日；遇超出本地日历边界时，工作日回退不能可靠识别节假日。双端复权因子缺失时不推算送转，需人工核对，不自动追改历史成交。
