# 第一批验收：第四轮修复复评

对象：`V06-ACCEPTANCE-BATCH1.md:273–286` 的 8 项修复，基线 `c929d75` 加当前工作区。不将已修复的旧反例重新计为缺陷，也不包含回测、撮合或风洞专项。

## 调度与后台

**正常路径通过。** 全新安装完成向导会调用运行服务启动逻辑；重启时禁用的作业重新启用后能实际注册；向导不会重写既有分钟任务的模式/进度；此前的坏日期后缀和非列表值现在按宽松/严格读取规则处理。仍有两项应区分于这些已修复的原反例：

1. **P1：非上海时区主机上，定时维护作业注册成功但执行时刻错误。** `quantide/web/pages/system/jobs.py:324` 以 `CronTrigger.from_crontab(...)` 预先构造触发器，未传时区。调度器在 `quantide/core/scheduler.py:21–23` 配置的上海时区没有覆盖这个触发器自己的主机时区。实际用 `TZ=UTC` 的独立进程、上海时区的 APScheduler 及正式注册函数计算：从北京时间 12 月 8 日 09:00 看，本应当日 17:35 运行的维护，下一次触发是 **12 月 9 日 01:35（上海）**。这是原先注册逻辑已有的问题，在本轮抽出的注册函数及重启用路径同样生效；不是说原“未注册”反例仍存在。建议注册时显式传有效调度时区，用 UTC 主机检查 `next_run_time` 的上海日期和时刻，而非仅检查非空。
2. **P2：首次启动后台服务时一次临时失败，完成向导仍返回且同进程重进不重试。** `quantide/web/pages/wizard_runtime.py:18–19,23–27` 以 runtime 已挂载为返回条件；`quantide/service/lifecycle.py:112–117` 注册出错只写日志，此时 `runtime_services_started` 仍非真。用真实交接函数并让首次 `_init_scheduler_jobs` 抛错、第二次可成功，连续调用两次完成交接：注册调用 **1 次**、runtime 已挂载、`runtime_services_started=False`。应分别判断是否需要建 runtime、是否需要启动服务；失败要可见，重试不应重复创建已成功的组件。

## 数据提供者：仍有影响的分支

3. **P1 / 日历前缀合并与内置适配器格式不匹配。** `quantide/data/models/calendar_frames.py:388–399` 只处理普通 `date` 列；Tushare (`quantide/data/fetchers/tushare.py:265`) 和 BaoStock (`baostock_daily.py:99`) 均返回以 `date` 为索引的表。只要上游未返回旧前缀、需要保留本地旧段，内置格式会跳过合并，后续完整性检查仍会拒绝。即使采用普通列，上游只截掉一部分旧前缀（如配置起点 2005，返回自 2003 年起，旧库自 2000 年起）也会在 `:395` 返回。验收应用适配器真实索引布局，验证缺少的旧段从本地保留、新区间内部缺口仍被拒绝。
4. **P1 / 认证优先级及错误日志。** `quantide/data/fetchers/budget.py:176,208` 使用任意子串 `401` 判认证错误，`600401.SH: 每日试用次数已用完` 会让有效凭据触发整批中止，而不是额度兜底。另 `budget.py:268` 的脱敏异常仍显式链接上游原异常；`quantide/service/data_sync.py:248` 用 `logger.exception()` 记录异常链。若供应商错误含 Token，任务短消息虽安全，服务日志仍可能保留原文。应识别明确的 HTTP 状态/认证措辞，并用仅含测试占位符的异常验证日志不泄露凭据。安装的 SDK 对非成功 HTTP 状态可能返回空表；只用抛出 `invalid token` 的替身测试，不能证明对真实 HTTP 401 也会整批中止（既有 SDK 边界，未访问真实服务）。
5. **P2 / 探测与实际下载的日期及时间解析不一致。** `quantide/service/data_source_access.py:172` 探测使用归一化函数却未传查询的日期边界：只返回前一个交易日、股票与 OHLC 正确的旧样本可以通过 20 次权限判定，实际下载同一日期却会裁成空表。另 `quantide/data/fetchers/tushare_minute.py:125` 直接将带时区时间转换为无时区 `datetime64[ms]`，输入合法 `+08:00` 时间戳可令整份报告抛 TypeError；分钟项是可选项，不应挡住成功的日频探测。应复用请求窗口、归一到市场时间并隔离分钟项格式错误。
6. **P2 / 在途换 Token 仍有一个更短的竞争窗口。** `quantide/data/fetchers/multi.py:619` 捕获指纹和 `quantide/data/fetchers/tushare_minute.py:141` 创建 SDK 客户端是两次独立读配置。两次之间若由 A 切换到 B，请求实际用 B、拒绝却记在 A 上。上轮“请求已发出后切换”和 `close()` 复位已修；此处应使用同一份凭据快照生成客户端及指纹。

## 本轮验证

- 扩展离线单测及 Web E2E：375 项通过，另加 11 项首装与健康状态 E2E，共 **386 passed，7 deselected**。另开干净进程仅跑最新 8 项：**8 passed**（与 386 重合，不累加）。另做真实定时触发计算、可控启动故障验证，未访问线上服务或等待真实交易时点。
- `mypy quantide`：545 个文件、0 错误；生产质量四项、`git diff --check`、`scripts.artifact_paths --check-layout` 通过。未跑全量单测、三端 CI、真实账户或安装器，不构成发版签字。未改生产代码及测试。
