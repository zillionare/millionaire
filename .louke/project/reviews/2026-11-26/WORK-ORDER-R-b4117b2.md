# 工单补充：b4117b2 代码审查结论（2026-11-26）

> 追加到 `.louke/project/reviews/2026-11-26/WORK-ORDER.md` 末尾。来源：4 组并行审查 + AWS Quick 对源码的抽查核实。
> 标"已核实"的条目，我已对照工作区 HEAD（77c40ee）源码确认；其余为审查员结论，Claude 修之前先写测试复现，复现不了就报告，不要硬改。
> 编号 R-xx。D-xx 是维护者决定，R-xx 是 review 发现。

## 发布阻塞（P0）

### R-01 策略指纹只哈希策略类本体（已核实）
- `quantide/service/strategy_wind_tunnel.py:404-421` `declaration_from_class` 用 `inspect.getsource(strategy_class)`，只取到类体；取不到时退回 `""`。
- **维护者裁决（2026-11-26，D-48）**：`quantide/` 包内的模块（含 `quantide/strategies/example/_ml_*.py`、内置因子库）属于**框架**，由开发期的测试与 review 保证正确；最终用户不得修改框架，**在文档中声明即可，不做运行时强制**，框架模块不进策略指纹。
- 因此 R-01 收窄为**用户侧代码**的三处缺口（仍是发布阻塞）：
  1. **用户策略文件只哈希了类体**：同一文件里的模块级函数和常量改了，指纹不变。修法：`source_hash` 改为哈希策略所在的**整个源文件**；策略文件 import 的、位于用户策略目录下的模块一并哈希，框架模块不哈希。
  2. **用户或 AI 写的因子插件源码不进指纹**：`strategy_gate.feature_intervals` 只记因子 ID 和周期。插件在用户目录，属于用户代码。修法：对来自插件的所选因子，把 `factor_source_hash`（`factors/plugins.py` 已有）写入指纹；内置因子不哈希。
  3. **`getsource` 失败时退回空串**：修法：读不到源文件时门禁判 `INCONCLUSIVE`，不得用空串。
- 附带（成本低，建议做）：指纹加入框架版本号 `quantide.__version__`，用户升级框架后旧 PASS 自动失效，需要重新检验。
- 文档：`docs/strategies.md`（或对应的策略编写文档）和 Skill 写明"`quantide/` 是框架，不支持修改；自定义逻辑放在用户策略目录"。
- 测试：改用户策略文件里的模块级函数 → `STALE`；改所用插件因子的源码 → `STALE`；读不到源文件 → `INCONCLUSIVE`；改 `quantide.__version__` → `STALE`。

### R-02 父进程用 pickle 读取 Provider 子进程的结果（已核实）
- `quantide/service/process_runner.py:370-389` 用 `pickle.load` 读子进程写的结果文件；`provider_runner` 的 check、discovery、sync 三条路径都走这里。
- 后果：Provider 是用户或 AI 写的代码，可以在 import 时替换 `_write_result`，或让返回值带 `__reduce__`，从而在 Web/CLI 父进程里执行任意代码，等于绕过了子进程隔离（不变量 4）。不是恶意代码时，反序列化抛 `ModuleNotFoundError`/`AttributeError` 也不在 except 列表内，异常会直接冲出 `run_isolated`。
- **维护者裁决（2026-11-26）：改用 JSON。**
  - 结果文件改为 UTF-8 JSON（`json.dumps(..., allow_nan=False)`），只允许 dict/list/str/int/float/bool/None。日期和时间统一转成 ISO 字符串，NaN/Inf 转成 `null` 或直接拒绝，DataFrame 等对象不得跨边界。父进程 `json.loads` 之后按各调用方的 schema 校验（至少校验顶层 `status` 和必需字段）。
  - 范围：所有执行用户或 AI 代码的 worker 都改，包括 Provider 的 check/discovery/sync、策略风洞子进程、因子插件发现与审计、AI 工具子进程。现有 worker 的返回值按设计本来就是"plain data"，先用 grep 确认没有 worker 返回非 JSON 类型；如果全部满足，直接把 `process_runner` 整体切到 JSON，不保留 pickle 分支。
  - 反序列化失败、类型不合规或超过大小上限（建议 64 MB）时，返回结构化的 `failed`，不抛到调用方。
- 测试：子进程返回带 `__reduce__` 的对象 → 父进程报 `failed`，不执行；返回非 JSON 类型 → `failed`。

### R-03 Provider 能直接 import 样本 API 抄答案（已核实）
- `static_scan.py:17` 只拦截路径字面量 `samples/v`、`assets/samples`；`provider_runner._prepare_child` 又把真实 `config_home` 绑定进子进程；`quantide/data/datasets/samples.py` 有 `read_sample`。
- 后果：Provider 写一行 `from quantide.data.datasets.samples import read_sample` 就能返回标准答案拿到 PASS，也可以在同进程里 monkeypatch 比对函数。AI 工坊里的模型为了"让风洞通过"很可能这样写，之后注册、启用、进仿真都会放行。
- 修法（两步，第二步可推到 v0.6，但第一步必须在 v0.5 做）：
  1. 静态扫描拒绝 import `quantide.data.datasets.samples`/`wind_tunnel`/`compare`/`registry`/`static_scan`，以及 `importlib`、`__import__`、`exec`、`eval`；配套一个"抄答案"坏 Provider 用例，必须判 `FAIL`。
  2. 比对放到另一个不加载 Provider 的进程：Provider 子进程只产出 frame（parquet），父进程或第三个进程负责比对。
- 和工单"Review 附带修复 3"（密钥环境变量）属于同一条隔离边界，一并处理。

## 发布前应修（P1）

### 门禁与指纹
- **R-04 部分配置不进指纹**：`strategy_gate.py:158-187` 只签 `PARAMS` 里的键加 14 个白名单键。例如 `max_universe_size` 不在其中，但它会改变股票池。修法：反过来签整个 `canonical_backtest_config`，只排除明确的纯展示键（`benchmark`、`save_logs` 等）。同一条里还要修：`stamp_tax` 进了指纹，但 runner 和 PaperBroker 只读 `stamp_duty`，费用键统一为一个规范名并在入口校验。
- **R-05 有几条路径进入运行时不过门禁（已核实）**：
  - `strategy_runtime.py:430-473` `start_strategy_runtime`（停止后再启动）和 `runtime_state._start_from_spec`（服务重启后自动恢复）直接从持久化的 spec 启动，并从磁盘重新加载策略类。PASS 之后改过的代码会直接跑进仿真。
  - `deploy_to_live`（`:374-407`）只有 `require_live_trading()`，不看策略检验结论。
  - 修法：paper/live 启动和恢复时都调用 `require_backtest_paper_gate`，并把部署时的指纹固化到 spec 里比对。指纹不一致时不启动，写一条风控事件提示重新检验。如果社区版的 `require_live_trading()` 一律拒绝实盘，实盘这一半记为 v0.6，只修仿真。
- **R-06 部署有竞态**：`deploy_to_paper` 先查有没有活跃实例，再跑耗时数秒的门禁，最后创建实例。双击或重试会建出两个仿真账户。修法：按 `portfolio_id` 加部署锁，覆盖"检查—门禁—启动"全过程。
- **R-07 报告存储读-改-写无锁**：`strategy_reports.py:71-82` 只在写入时持锁，读和合并不在锁内。并发写入会丢掉刚写入的 PASS；`by_fingerprint` 只增不减。修法：同一把 FileLock 包住整个读-改-写，`by_fingerprint` 按策略只保留最近 N 条。

### 风洞重放的市场和真实回测不是同一个
- **R-08 不配置股票池时，重放只保留"窗口内每天都有完整行情"的股票（已核实；维护者裁决：v0.5 修复，升为发布阻塞）**：`local_market_snapshot.py:624-650` `_covered_universe` 要求 `sessions == len(expected)`。窗口内停过牌、新上市、退市的股票全部被剔除，这是幸存者偏差。S2–S5 因此是在一个净化过的市场上通过的，停牌、涨跌停、次新股的处理路径从没被检验过，而这正是 S4 要查的内容。显式股票池只要有一只停牌一天，就直接报 `LocalMarketIncomplete`，含停牌股的策略永远进不了仿真。修法：股票池按决策日当时可见的数据（上市/退市日）确定；停牌在签名里显式表示（无成交行或 `suspended` 标记），交给 broker 的停牌规则处理，不排除也不拒绝。
  - 验收：同一区间、含停牌股和区间内新股的股票池，风洞重放的订单/成交与正常回测逐笔一致；签名覆盖停牌行；只有真正缺数据（非停牌）的切片才判 `INCONCLUSIVE`，且报告里列出缺口。
- **R-09 1d/30m 重放的预热固定 80 个交易日**：`strategy_gate.py:73` `WARMUP_SESSIONS = 80`，只有 1M 读取策略声明的历史长度；本地历史不足时，1d/30m 会静默截短预热（1M 则报错）。`train_window` 调大或因子需要 120/250 日窗口时，重放和真实回测不一致。修法：预热长度由策略或预设声明，不足时一律拒绝。
- **R-10 风洞在 15:00 槽位默认当日日线已可见**：`strategy_market.py:660-675` `_perturb_intraday_daily` 在截断点 ≥15:00 时不扰动当日日线。这和 D-39 的规则冲突，属于判定本身的漏洞，修 `align_daily_to_slots` 补不上。修法：按 D-39 的同一个规则函数决定扰动范围：默认当日日线不可见；只有 cheat_on_close 下的最后槽位在决策时点可见当日 forming bar。
- **R-11 `index_pit` 选池用的指数成分不在签名内**：`write_local_market` 不写 index_weight，子进程读的是未签名的全局存储。修法：把窗口内（含预热）的成分快照一起签名并物化，读不到时判 `INCONCLUSIVE`。把握中低，先确认 `offline_market()` 有没有替换成分存储。

### 数据就绪与 Provider
- **R-12 覆盖判定"窗口内有一行即覆盖"（已核实）**：`coverage.py:304-330` 中，标的只要有 1 行就算覆盖；整市场模式下，一个市场只要有 1 只股票有数据就算覆盖。例如 `adj_factor`/`limit_price`/`st_status` 只同步了最近一个月，长区间回测仍判就绪，复权和涨跌停逻辑在其余时间失效。`_read_parquet` 还会吞掉损坏分区的异常。修法：按（市场 × 交易日）计算缺失，至少要求覆盖到 start 和 end 附近的交易日；读分区失败记为缺口，不返回 None。
- **R-13 注册表损坏时静默回退到内置数据源（已核实读路径）**：`registry.load_registry` → `read_json_dict` 解析失败返回 `{}`，所有启用记录消失，readiness 随即把原来由扩展 Provider 负责的切片判为"内置数据源可服务"。修法：区分"文件不存在"和"解析失败"，后者抛 `ProviderRegistryError`，readiness 记为缺口。
- **R-14 readiness 校验指纹时，源文件缺失直接放行**：`readiness.py:180-196` 文件不在默认目录时，拿记录自己和自己比较；能力声明也取自持久化值。修法：文件缺失 → `STALE`，与 `_require_current_pass` 保持一致。
- **R-15 sync 不检查返回行所属市场**：`provider_sync.py:163-191` 按 (date, asset) upsert，只启用了 SH 的 Provider 返回 SZ 行时，会覆盖 SZ 归属者的数据。修法：写入前按 `market_for_asset(asset) == market` 过滤，越界行计入 refused。
- **R-16 sync 报告与实际写入不符**：`bars:1d`/`calendar`/`security_list` 实际没有写入，却报告 `rows_written=N`、`status=OK`；中途失败时不说明已有部分写入。修法：不支持写入的数据集标 `not_writable`，`rows_written` 记 0；先全部读取并校验，再统一写入，或逐切片返回结果。
- **R-17 `security_history` 按 `valid_from` 分区裁剪文件**：窗口开始前生效、至今仍有效的记录在读取前就被丢掉，总报 `missing_asset`，门禁变成假阻断。修法：不按分区裁剪，只用行级区间过滤。
- **R-18 Web 的 async 路由里同步 spawn 子进程**：数据源页每次渲染都 spawn 一次发现子进程，最长阻塞事件循环 15 秒，启用操作最坏约 30 秒。策略报告页也在 async 处理函数里同步签名全市场，并每秒轮询（A 组 #9），可能拖慢 09:30 的 next_open 下单。修法：用 `run_blocking` 或 `asyncio.to_thread` 包住；结果按 mtime 做短 TTL 缓存；轮询接口只返回作业状态，不重算结论。

## 可后续（P2，记入 v0.6 或顺手修）
- 快照摘要依赖 `polars.hash_rows`，不同 polars 版本间不稳定；daily_basic 没做重复键校验，摘要可能不确定。
- 显式股票池时 `excluded_assets` 进了摘要，补录无关股票会打破签名。
- 1d 物化行情的 calendar 不在摘要内；`expected_digest` 为空时子进程跳过校验。
- 1d 签名路径不拒绝 NaN/Inf（30m/1M 都拒绝）。
- `backtest_restore` 恢复时忽略策略类上的 fill 声明；spec 缺失时伪造 `status=finished`。
- PaperBroker 的费用和滑点读未合并默认值的 config；竞价保护价在回测中用 `max(eps, slippage)`，仿真只用 `eps`。修 D-47 时一并统一。
- `lightgbm_1d` 的 `REQUIRED_DATASETS` 漏了 `daily_basic`（默认 `market_cap_trim` 依赖 `total_mv`）。
- 用户目录下的策略在 spawn 子进程中可能无法 import（`__module__` 是动态名）。结果是拒绝而非放行，但门禁对用户策略不可用。先用 `strategy init` 生成一个策略复现。
- AI 工作台可以用自报的 `STRATEGY_ID` 写入别的策略的报告键；`RESERVED_STRATEGY_IDS` 是驼峰写法，而 `ARTIFACT_ID` 只允许小写，保留名检查永远不触发。
- `ai_strategy_tools` 把所有 `ValueError` 都报成 `preset_invalid`；离线风洞不校验组合里的因子。
- AI 会话关停时只 join 每个会话最新的线程。
- 未来扰动审计的"首个差异"把两边都是 NaN 的格子当作差异（只影响展示的证据，不影响判定）。
- CLI `strategy check --backtest` 的 `ok` 和退出码只看报告状态，不看门禁结论。
- `provider check <path.py>` 会 import 同目录下所有 `.py`。
- 指纹在父子进程往返后类型被改写，register 报误导性的"检查期间发生变化"。
- 注册表启用有 TOCTOU 窗口；aux 分区读-改-写无锁。
- 超时常量写死（发现 15 秒、sync 150 秒）；AI 工具子进程没有内存预算。

## 审查结论摘要
- 门禁判定本身是"出错即拒绝"，未来扰动审计的向量化改写与原语义等价，Provider 的所有生产入口确实都走子进程。这三处做得好。
- 真正的风险集中在两类：
  1. "指纹 = 身份"不成立：辅助模块、因子源码、非 PARAMS 配置、指数成分都不在指纹内（R-01、R-04、R-11）。
  2. 风洞证明的不是真实回测：重放股票池剔除停牌和次新股、预热固定、15:00 规则（R-08、R-09、R-10）。
- 隔离边界有两个洞：pickle 回传和抄答案（R-02、R-03）。
- 建议 v0.5 修完 R-01～R-18 再发布。R-08 改动面最大，如果维护者认为要推迟，至少在发布说明里写明"风洞重放剔除窗口内不完整的标的"。

## 独立复跑结果（2026-11-26，Claude Code 在 mini-one 上只读执行，HEAD 77c40ee）

- unit + ground_truth + quality：**6403 passed, 3 skipped**（858s）；e2e：**299 passed, 22 skipped, 21 deselected, 0 failed, 0 error**（557s）。与上一轮自报逐项一致。
- 门禁 `check_quality` / `mypy`（479 文件）/ `--check-layout` / `git diff --check` 全 PASS。
- `run_v05_acceptance.py`：228 passed，`26/26` 覆盖，但 scope 只有 `AC-50*`；矩阵里没有任何 `AC-52xx` / `AC-53xx`。这证实了 D-45（B4）的缺口。
- **R-19 e2e 有 17 个用例因合成夹具缺失而永远跳过**：`tests/assets/synthetic/` 目录不存在。其中 `test_fr_014_calendar.py` 跳过 12 个，`test_fr_011_day_strategy.py` 跳过 4 个，`test_fr_013_risk_strategy.py` 跳过 1 个；另有 3 个占位跳过（FR-125、FR-360、reject logic pending）和 1 个"待 PR3 补齐"。修法：生成并提交夹具，或在生成脚本缺失时让 CI 失败；占位跳过逐条确认是否仍有效，过期的删除，或改成带原因的 xfail。RELEASE-READINESS 里 e2e 的 22 skipped 要逐条说明原因。
- **R-20 本地默认配置不禁网，与 CI 不一致**：`pyproject.toml` 的 `addopts` 只有 marker 过滤；CI 和 `run_v05_acceptance.py` 显式带了 `--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost`。**维护者裁决：保持现状，不改。** 这是开发期（含测试）的泄漏，后果不严重；CI 已经禁网。
- 次要：`init_wizard.py:986` 有一条 `coroutine ... was never awaited`（测试里的 AsyncMock）；`quantide/data/sqlite.py` 有大量 Polars String→Date 弃用告警（Polars 2.0 前要处理）。

## D-49 dev stub 模式 v0.6 移出生产代码（维护者裁决 2026-11-26）

- 现状：`quantide/config/dev_stubs.py` 反向 import `tests.e2e.support`，只能在源码仓库里用；`quantide/` 内约 7 个文件为它写了分支，其中 `StockList.load` 在 stub 模式下强制刷新证券列表，正是 e2e 偶发访问 Tushare 的根源。
- 决定：**v0.5 不动**。v0.6 改为一个独立的开发启动脚本（放在 `scripts/` 或 `tests/` 下），在启动前打补丁，效果不变；`quantide/` 里不再出现 `dev_stubs_enabled()` 分支，`--stub` CLI 参数随之移除或改为调用该脚本。
- v0.5 只做一件事：在 RELEASE-NOTES 的"已知限制/计划"里写明这一项。
- `.git/qw_review/`（review 时放的只读 git 解析脚本和 diff）与本工单无关，不要提交；维护者确认后由 AWS Quick 删除。

## D-50 R-03 的威胁模型裁决（维护者裁决 2026-12-02）

- 第二轮回归审查发现 `static_scan.py` 仍可被两种写法绕过：(1) `globals()`/`locals()` 配合字符串下标取出 `__builtins__['eval']`；(2) 普通 `import os` 配合运行期字符串拼接的路径读取样本文件。这两点都需要专门研究扫描器实现、故意构造绕过写法，不是顺手之劳会碰到的代码。
- **维护者裁决**：这不是发布阻塞问题。millionaire-ce 的数据源插件是用户（或用户指挥的 AI）为自己编写、自己使用，不对外发布给第三方运行；威胁模型应当假定插件作者善意，而不是假定其为潜在攻击者。R-03 第 1 步已经挡住了"顺手抄近路"的常见写法（直接 import 样本模块、`sys.modules` 打补丁、相对导入、`importlib.util` 别名等），这正是实际会发生的场景（尤其是 AI 为了让检查通过走捷径）；`globals()/locals()` 下标这类专门绕过已经超出"图省事"的范畴，属于故意绕开自己装的自检，不在需要防御的范围内。
- **不要求修复** `globals`/`locals` 下标绕过与非 `quantide.*` 模块的路径拼接绕过；R-03 第 2 步（比对放到不加载 Provider 的独立进程）仍按既有决定推迟到 v0.6。
- **唯一要求**：`docs/data-providers.md` 等文档中若有"严格拒绝动态执行"一类绝对化表述，改为准确描述其定位——这是帮助善意作者避免常见误用的检查，不是防对抗的安全沙箱；不要让读者（人或未来的 Agent）误以为这是一道安全边界，从而在别处做出错误假设（例如误以为可以安全运行不受信任的第三方 Provider）。
- **适用范围的边界**：如果未来 millionaire-ce 开放 Provider 插件的分享/安装市场（即需要运行他人编写的 Provider），本裁决的前提（"插件作者是自己"）不再成立，需要重新评估 R-03 的威胁模型和第 2 步是否该提前。
- 可逆性：高。
