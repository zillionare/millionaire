# 验收第一批：第二轮补充修复再评审

核对对象：`V06-ACCEPTANCE-BATCH1.md:238–251` 对 R1–R9 的最新修复声明，本地 `main @ c929d75` 加未提交改动。不是重新审查回测或风洞。只记录在当前工作区仍可触发的问题。

## 需要处理的发现

1. **P1 / R3，停牌清单迁移没有覆盖全部读者。** `quantide/service/minute_gaps.py:73` 写入 `{schema_version, source, assets}`，但 `quantide/service/local_market_rules.py:119–140,175` 仍将顶层各键当证券。用相同标的和日期对照：旧无版本文件在回补端返回 `{}`，本地快照端却返回一条停牌；由 `record_suspensions()` 写入 v2 后，回补端返回一条，快照端却返回零条。`local_market_context.py:109` 实际使用后者。这既延续了旧的错误豁免，也丢失了新证据。建议为分钟清单共享一套读端；保留日线清单独立的兼容策略，并从正式写入器测到两个读者。
2. **P1 / R2，查看任务列表仍能触发每日维护。** 新增受保护的写入口正确地先检查管理员；但 `quantide/web/pages/system/jobs.py:631` 的列表处理器调用 `_init_scheduler_jobs()`，后者在维护启用时无条件提交一次 `date` 类型的 `data_maintenance_startup`（`:353–360`）。列表只要求已登录，没有管理员判断。这里是静态调用链核对，未访问真实服务。把启动补跑移到应用生命周期，使列表只读；用替身调度器验证普通角色查看列表不创建作业。**相邻既有保密问题**：`quantide/web/pages/system/datasource.py:262–268,146` 的普通读取会把已保存 Token 作为密码框原值返回。隐藏显示不是保密，应按角色裁剪配置，表单不回送已保存的原文。
3. **P2 / R5，两次设置页启动已互斥，但向导仍可清除另一个所有者的运行状态。** `quantide/web/pages/init_wizard.py:812–828` 只检查核心初始化标志，随后清空整个状态；`quantide/web/pages/wizard_sync.py:326–335` 又将 `minute30_running` 写为 `False`。离线预留设置页所有者后，让向导进入核心同步等待，实得“所有者仍存在、对外 running=False”。此外，成功预留后在同一事件循环轮次立即调用 `stop_wizard_sync()`，任务尚未开始就被取消，后台任务数为 0 而 owner 和 running 留存；同进程再启动返回 False。后一种情况限同进程复用，进程重启自然会清理。建议将可见状态与所有者绑定，在取消早于协程执行时也对称释放，并覆盖跨入口场景。
4. **P2 / R3，v2 回补读端不核对来源或单条日期。** `quantide/service/minute_gaps.py:41–52,127` 只看版本号，未检查 `source`。临时空库搭配标为 `inferred` 的 v2 清单，实际返回“无需补齐”；换为正确来源但一条非法日期，整个 `coverage_starts()` 抛 `ValueError`。这是损坏或非预期清单的边界，不是声称当前正常写入器会产出坏文件。应拒绝无效证据，保留该日期待重验。

## 数据提供者与日历

5. **P1 / R1，换回 BaoStock 可能让正常日线同步直接失败。** `quantide/data/fetchers/baostock_daily.py:84–87` 请求的日历只到今天；如旧 Tushare 日历还含未来交易日，`quantide/data/models/calendar.py:268` 会因新尾部较短拒绝替换，整个同步卡在日历阶段。应分开校验已发生的历史和未来排程；同时首尾和总数也不能证明历史中间日期未丢（旧 `5/6/7`、新 `5/7/8` 即反例）。首次非空但截断的响应亦不受旧历史比较保护。建议测试“清空 Token 后仍能同步到今天”和“新增未来交易日不能抵消遗失的历史日期”。
6. **P1 / R4，认证失败未在整批回补边界终止。** 聚合器已可把账户认证错误返回给上层而不走 BaoStock，但 `quantide/service/minute_backfill.py:248–249` 抹平其类型，`_commit_asset` 捕获后在 `:226–228` 继续下一标的。无效 Token 可被全沪深标的重复使用，最后只报告失败数。应在首个账户级认证失败处停止整批，保留错误原因。
7. **P1 / R9，探测与下载对证券身份仍不是同一契约。** `quantide/data/fetchers/tushare_minute.py:68,85–108` 将 `ts_code`、`trade_time` 声明为必需，但下载时实际缺 `ts_code` 会填上请求的股票，缺 `trade_time` 也接受 `date`。这让探测拒绝的响应可以在正常抓取中作为该标的行情通过校验。下载端应与探测端共用完整的必需列及证券身份校验，不能靠填写请求参数证明响应归属。
8. **P2 / R4、R8，错误分类与缓存仍有不一致。** `quantide/data/fetchers/tushare_minute.py:159`、`quantide/service/data_source_access.py:130` 只要错误文本含 `daily` 就可能把普通超时（如 `daily maintenance timeout`）变成每日额度耗尽或拒绝。`:399,425` 还将未知权限写成 BaoStock 来源，而实际动态路由仍先试 Tushare；并发结果的汇总（`:303`）只选首个失败，可能遮住另一条已确认的额度拒绝。`quantide/data/fetchers/multi.py:369` 的运行期拒绝标志没有绑定 Token；换新 Token 后，同一长任务仍可能跳过它。建议以结构化错误优先级、凭据指纹和明确的额度措辞贯穿探测、界面报告与实际路由。此项不反对文档明确拍板的 20 次突发探测策略。

## 本次验证

- 三批离线测试：231 + 36 + 49 = **316 passed**，另有 **7 deselected**（项目默认标记过滤）。覆盖新增第二轮回归、原受影响单测、任务/设置页端到端以及本地日线、分钟、月线快照。上述清单读写对照和任务所有权反例是另外执行的临时探针，不属于这 316 项。
- `mypy quantide`：545 个文件、0 错误。`scripts.check_quality` 四项通过；`git diff --check` 与 `scripts.artifact_paths --check-layout` 通过。未运行全量单测、真实行情源、三端 CI 或线上账户测试；未改业务代码和测试。
