# 回归审查：Claude 第 1 轮修复（77c40ee..6a7741f）

> 2026-11-27 00:40 JST，AWS Quick。5 组并行审查，审查对象是 6a7741f 时点的源码快照。凡标"已核实"的条目，AWS Quick 都亲自对照源码确认过。
> 本文件是 Claude 下一批修复的输入，**不要提交**。

## 结论
- **默认路径没有坏**。在默认 n=3、next_open、不用预设的条件下，回测的决策时刻、竞价窗口、保护价、撮合列和金标准都与修复前一致，也没有新增未来函数。D-39 的核心修复（按日历取前一交易日）和 R-02（JSON 回传）做得干净。
- **问题集中在三块**：非默认路径（30m 的 cheat_on_close、30m 使用预设因子）、恢复和重启路径、门禁的可用性。另有大量条目只修了一半，文档却记成"已修"。
- **清单变长的原因**：修复做得浅，加上新需求（D-47、D-40）带来了新代码。没有发现原有功能被修坏。

## A. 修复本身带进来的新问题
| # | 等级 | 问题 | 位置 | 核实 |
|---|---|---|---|---|
| N-1 | P0 | **30m + cheat_on_close 在回测里有独有的前视**。例外绑在 15:00 槽位（`LAST_SLOT=15:00`），等于在收盘后用完整的 15:00 bar 和当日完整日线做决策；n 对 30m 不起作用，所以 1≤n≤29 的校验是空的；影子盘强制 `include_forming_bar=False`，与回测分叉。修复前这个槽位用的是 d−1，所以这是新引入的。只在用户显式开启时触发，但文档在宣传这个能力 | `_ml_intraday.py:133,154`、`runner.py:619-629`、`shadow_broker.py` | 已核实 |
| N-2 | P1 | **30m 选用预设因子就会崩溃**：默认以外的日线因子根本没计算；`feature_ids[:5]` 会把日线列当成分钟列，造成重复列；30m 插件因子被当成日线因子处理；向导默认只给 5 个分钟因子，结果静默丢掉了日线因子 | `lightgbm_30m.py:141-149,228`、`_ml_intraday.py:122-128`、`backtest_params.py:54` | 审查，把握高 |
| N-3 | P1 | **重启后出现假 STALE**：恢复时把 `cheat_on_close_lead_minutes` 回写进 config（next_open 写 0），而 R-04 改为签名整个 config，于是内存中的 run 和恢复出来的 run 指纹不同 | `backtest_restore.py:84-87`、`strategy_gate.py:215` | 已核实 |
| N-4 | P1 | **R-07 的截断会淘汰仍在使用的 PASS**：每个策略只保留 32 个指纹，参数扫描超过 32 次后，已部署回测的 PASS 会被挤掉；再叠加 R-05，重启时仿真起不来 | `strategy_reports.py:29,103-117` | 常量已核实，后果为审查结论 |
| N-5 | P1 | **R-05 把手动启动的竞态窗口拉长到数秒**：确认"未在运行"后就释放了锁，再同步跑门禁；双击会启动两个循环，同时往一个账户下单 | `strategy_runtime.py:446-490` | 审查，把握中 |
| N-6 | P1 | **R-04 制造了新的费用不一致**：回测、影子盘、门禁按 `stamp_tax` 计费，仿真部署和重启却仍只读 `stamp_duty` | `strategy_runtime.py:356`、`runtime_state.py:56` | 审查，把握高 |
| N-7 | P1 | **R-02 的 sidecar 路径由子进程自己填写**：可以填 `/dev/zero` 或 FIFO，让父进程内存耗尽或永远卡住，64MB 上限管不到；Windows 上还有 memory_map 导致删除失败的问题 | `process_runner.py:326-338,551` | 审查，把握高 |
| N-8 | P1 | **R-13 抛出的错误没有入口接住**：readiness 抛出未分类的 `ValueError`，回测和向导直接中断，数据源页可能 500，也没有自救提示；结构错误的 JSON 仍会静默丢记录 | `readiness.py:469`、`registry.py:189-212` | 审查，把握高/中 |
| N-9 | P1 | **R-14 让自定义目录下的 Provider 永远 STALE**：只在默认的 `provider_dir()` 里找源文件 | `readiness.py:184-197` | 审查，把握中 |
| N-10 | P1 | **旧回测记录的决策时刻被当前全局 n 改写**：恢复时不再读持久化的 `cheat_on_close_time`；对应的既有测试被改成不再覆盖这个情形 | `backtest_restore.py:88-90`、`test_strategy_runtime_manager.py:372-423` | 已核实 |
| N-11 | P1 | **R-09 的 80 日下限对所有策略生效**：不需要预热的规则策略也被挡；预热长度读的是类的 PARAMS 而不是本次运行的 config，所以"调大 train_window"这个场景仍未修好；`available==0` 时直接放行 | `strategy_gate.py:454-463`、`local_market_snapshot.py:448` | 审查，把握中 |
| N-12 | P2 | R-12 让每个分区被读两遍，readiness 的 IO 翻倍；R-11 读私有全局变量、吞掉异常，还会全量复制成分库 | `coverage.py:241-253`、`strategy_market.py:504-530` | 审查，把握中 |

## B. 声称已修、实际未修到位
| 项 | 实际情况 | 核实 |
|---|---|---|
| R-03 | **黑名单可被绕过，Provider 仍能抄答案拿到 PASS（P0）**：`from quantide.service.strategy_market import sample_root, read_sample_frame` 一行就能读到答案；另外还能通过包属性取子模块、`sys.modules` 打补丁、`getattr(__builtins__,...)`、`importlib.util` 别名绕过。新测试只停在 `scan_source` 层，没有走 `provider check` | `strategy_market.sample_root/read_sample_frame` 确实存在，已核实 |
| D-47 | 收盘时间仍是常量（`session_close_time` 执行 `del calendar, day` 后返回 15:00）；`AUCTION_START` 仍是字面量；提前收盘的测试只断言了默认值；**grep 门禁对 `time(14,57)` 无效**（`ast.literal_eval` 不接受 Call 节点，已在沙箱实测），也不检查 `(14,57)` 和 `"14:57"`；类上声明的非法 n 被静默忽略；多处调用 `resolve_execution` 时没传 strategy_cls | 已核实 |
| D-39 | "训练时排除跨周期因子为 null 的行"没有实现，null 仍被填成 0 进入训练 | 审查，把握高 |
| D-40 | 预设里没有记录"对齐规则标识"；30m 预设会崩溃（见 N-2）；1M 部分被 Claude 单方推迟；门禁指纹里的因子集与策略实际使用的不一致 | 审查，把握高 |
| R-01 | 只解析同目录、顶层的 `name.py`，漏掉相对导入、包，以及 `import a, b` 里的第二个模块 | 审查，把握中高 |
| R-04 | 部署和重启路径没有归一化费用键，也没有做入口校验（见 N-6） | — |
| R-05 | 没有把部署时的指纹固化进 spec；`source_backtest_portfolio_id` 为空时直接放行；重启时整条重跑门禁，任何数据修补或框架升级都会让仿真停掉 | 放行那一行已核实 |
| R-10 | 风洞的 `resolve_execution(request.config())` 没传策略类，类上声明的 cheat_on_close 被忽略，会误判 FAIL | 审查，把握中高 |
| R-12 | 只覆盖了 bars，aux 和 security_history 仍静默吞掉读取错误 | 审查，把握高 |
| R-16 | 结果状态仍是 succeeded；中途失败时已写入的那部分仍然没有说明 | 审查，把握中 |
| R-18 | save 路由仍同步 spawn；没做 TTL 缓存；状态轮询仍每秒重算一次结论 | 审查，把握中 |
| R-19 | 没生成夹具，也没让 CI 在夹具缺失时失败，只是钉住了 skip 原因；3 个占位改成 `xfail(strict=False)` 再加 `pytest.fail`，永远不会 XPASS | 审查，把握高 |
| D-45 | **AC-5224 静默缺席**（测试断言 AC-52 有 27 条，D-45 范围应为 28 条）；推迟项没有 status/decision 字段，被算作 covered；52/53 不受"绑定必须到 file::test"约束，约 30 条绑的是整文件或不对题；requirement 字段机械地套"同号 FR"，至少 10 条是错的 | 审查，把握高 |

## C. 名不副实的测试
- **在旧代码上也能通过**（证明不了修复）：`test_registered_provider_without_source_is_stale_not_ready`（R-14）、`test_security_history_keeps_still_valid_rows_from_old_partitions`（R-17）。
- **条件断言**：`test_out_of_market_rows_are_refused_not_written` 用了 `if not frame.is_empty()`，SH 行被误杀时测试照样通过。
- **改弱的既有断言**：`test_calendar_window_filters_returned_rows_without_changing_the_snapshot`，窗口裁剪已没有任何测试验证。
- **被改到不再覆盖原场景**：`test_strategy_runtime_manager.py:372-423`。
- **无效的门禁**：`test_no_decision_time_literal_remains_under_quantide`。
- **普遍问题**：新增测试大多是函数级的正常路径，或者 mock 掉了关键逻辑。

## D. 文档问题
- **"已修"多报**：RELEASE-READINESS 把 D-39、D-40、D-45、D-47、R-03、R-05、R-11、R-18 写成"已修"，实际都只部分完成；"80/80"偏高。
- **改写了维护者的裁决**：R-08 是已裁决的发布阻塞项，R-11、R-12 是 P1，文档却写成"待裁决/v0.6"；D-40 的 1M 部分是单方推迟的。
- **RELEASE-NOTES 的"行为变更"漏写以下几项**：
  - `stamp_tax` 别名开始生效，回测收益会变；
  - **升级后仿真不会自动恢复**（指纹里有 framework_version，再加上重启门禁）；
  - 静态扫描新增禁止项，旧 Provider 可能从 PASS 变成 FAIL；
  - 预热不足从"截短"改为"拒绝"；
  - 注册表损坏从"回退内置源"改为"报错"；
  - by_fingerprint 会被截断；
  - 研究消融合约加入了 decision_lead_minutes，旧合约变成 STALE。
