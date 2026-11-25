# v0.5 发布准备进度（2026-11-25）

执行约定沿用 [OVERNIGHT-PLAN](../2026-11-24/OVERNIGHT-PLAN.md) §5/§6；自行拍板的决定写 [DECISIONS](../2026-11-24/DECISIONS.md)。时间均为 Asia/Tokyo（JST）。

## 2026-11-25 23:16 接管核对（只读）

- 状态：完成
- 提交：无
- 检查：`git status --short` / `git branch -vv` / `git worktree list` / `git stash list` / `git reflog`；全量 `tests/unit` + `tests/ground_truth` + `tests/quality` **6380 passed, 3 skipped**（857s）；`check_quality` 四项 PASS；`mypy quantide` 479 文件无错；`--check-layout` 通过；`git diff --check` 干净。
- **接管时状态与交接说明不一致（重要）**：
  - 当前分支 `codex/v05-003-multi-interval`，HEAD `bb998a1`，与交接说明一致。
  - 但 **11-25 的全部 opencode 产出仍在未提交工作区**：76 个已跟踪文件被修改、29 个未跟踪文件（含 `run_readiness.py`、`strategy_gate.py`、`coverage.py` 等 8 个新模块与 5 个新 e2e 文件），合计 +6609/−807。`.louke/project/reviews/2026-11-25/` 的 8 份 round 记录本身也未提交。
  - 每份 round 记录都明确写着 "No commit, staging, push, tag, release, merge or deployment was performed"，与交接说明"产出体现在 git 提交"不符。**以仓库为准**：这些工作没有任何 git 提交，只存在于工作区。
  - 第二个 worktree `/private/tmp/millionaire/86bf9d000c05/fix-wizard-realtime-next`（分支 `codex/fix-wizard-realtime-next`，HEAD `538666c`），工作区干净，未触碰。
  - `git stash list` 为空。
- **opencode 是否仍在改仓库**：未发现活跃写入。最后一次文件改动 21:39，opencode 会话在 23:10–23:11（JST）连续因 `AI.Error: no available account` 失败后停止；23:11 后日志仅剩 HTTP 心跳；仓库内近 15 分钟无任何文件改动；无 pytest/构建进程。判定为**已停止**，可以接管。
- 下一步：把工作区产出按主题提交，再逐项推进发布阻塞。
- 阻塞/待维护者：见 RELEASE-READINESS.md。

## 2026-11-25 23:20 分支与发布分支确认

- 状态：完成
- 提交：无
- 检查：`git log --oneline bb998a1..HEAD` 为空；`538666c` 的 6 个文件对当前 HEAD 做 `git apply --check --3way` 全部 cleanly（无冲突）。
- 决定：v0.5 发布分支取 `codex/v05-003-multi-interval`（opencode 最后工作的分支，已含 002 与 003 全部提交）。`538666c` cherry-pick 到该分支。
- 下一步：先把接管时的工作区产出提交，再 cherry-pick `538666c`，避免把两批改动混在一个提交里。

## 2026-11-25 23:41 提交接管时的工作区产出

- 状态：完成
- 提交：`26a183b docs(reviews): record the 11-25 rounds and the two maintainer decisions`
- 检查：`check_quality` 四项 PASS；`mypy quantide` 479 文件无错；`git diff --check` 干净。
- 说明：先尝试按主题分包提交（文档 / provider 隔离 / 策略门禁），被 pre-commit 拦下——门禁与 mypy 检查整棵树，而树内新模块互相依赖（`strategy_gate` 依赖 `local_market_snapshot`，后者依赖未提交的 `local_market_context`），任何中间状态都无法单独通过 `mypy`。改为一次性提交全部 11-25 产出（99 文件，+14230/−807）。
- 抑制自查：移除 `provider_runner.py` 两处新增的 `# noqa: BLE001`，改由 `process_runner` 把逃逸异常转成结构化失败；本轮新增 0 处 `noqa`/`type: ignore`/`pragma: no cover`。
- 下一步：cherry-pick `538666c`；修 e2e 污染；补 AC 证据。

## 2026-11-25 23:50 修复 e2e 跨文件污染（真实缺陷）

- 状态：完成
- 提交：（随下一个提交）
- 检查：`tests/e2e/web/test_monthly_gate_recheck_journey.py` + `test_provider_web_isolation.py` 6 passed。
- 根因：`tests/e2e/support/system_settings_session.py::open_system_settings_client` 调 `init_data(get_data_home(), init_db=False)`，默认 `fetch_missing=True`。当 `paper_session` 打开 dev-stub 开关时，`StockList.load` 走 `dev_stubs_enabled()` 分支**强制用真实 fetcher 刷新证券列表**，而 `ensure_dev_stubs_started()` 只在 `create_app` 里调用，此时尚未执行，于是发出真实 Tushare 请求，被 `--disable-socket` 拦成 `SocketConnectBlockedError`。表现为随机的 setup ERROR（哪个 `paper_session` 用例先触发取决于执行顺序）。
- 修复：显式传 `fetch_missing=False`——`_seed_market_data` 已经写好 calendar 与 stock list，本来就不该联网。
- 下一步：全量 e2e 复跑确认。

## 2026-11-26 00:10 补齐 AC 证据

- 状态：完成
- 检查：相关文件测试全过（`test_strategy_cli.py` 25、`test_provider_cli.py` 45、`test_provider_sync.py` 10、`test_compare.py` 20、`test_strategy_gate.py` 的 feature_intervals 2、`test_builtin.py` 23、`test_sample_case_coverage.py` 10）。
- 新增：AC-5302 的 `bar_interval` 逐项断言、AC-5207 的 `InvalidMetadata`/重复 id 诊断、AC-5227 的 calendar 窗口语义、AC-5204 的成交额单位提示、AC-5315 的 `feature_intervals` 来源周期、AC-5225 的内置 Tushare 完整风洞（SH/SZ/SH+SZ/SH+SZ+BJ）、D-37 的北交所钉住用例。
- 发现并记录（未擅自处理）：AC-5315 与实现直接矛盾（注册表拒绝 1d→30m）、AC-5323 的 30m 因子未注册为插件故风洞路径不可达、AC-5218 的“剩余预算”未实现、`DuplicateProviderId` 是死分支、**样本集 30m 聚合与日线不一致**（37 个可比交易日里 16 天 high/low、29 天成交量不一致）。
- 下一步：等全量 e2e，然后提交。

## 2026-11-26 00:45 提交主体产出与 cherry-pick

- 状态：完成
- 提交：`b4117b2 feat(v0.5): land the 11-25 strategy gate, provider isolation and readiness work`；`e5f9520 fix(wizard): keep the realtime step from failing silently`（cherry-pick 自 `codex/fix-wizard-realtime-next`）
- 检查：`check_quality` 四项 PASS；`mypy quantide` 479 文件无错；`--check-layout` 通过；`git diff --check` 干净；`tests/unit/quantide/{service,data,factors}` 2427 passed；`test_wizard_realtime_choice.py` 9 passed；`test_init_wizard_data_sources.py` 8 passed。
- 说明：`b4117b2` 首次提交被 `ruff-format` 改写 11 个文件而中止（纯折行，−73 行），重跑门禁后再次提交通过。
- 全量 e2e：两次 297/298 passed，零 FAILED；其中一次出现 1 个 setup ERROR（`test_isolated_check_does_not_import_in_the_parent`），单独跑通过，第三次全量为 0 ERROR。判定为残余间歇性竞态，继续定位。
- 下一步：定位残余 e2e 竞态；整理 AC 总表与汇报。

## 2026-11-26 01:30 收尾验证

- 状态：完成
- 提交：`bcb09bb test(data): pin the fourth bad-provider class and record the release audit`
- 检查：全量 `tests/unit` + `tests/ground_truth` + `tests/quality` **6403 passed, 3 skipped**（856s）；全量 `tests/e2e` **299 passed, 22 skipped, 21 deselected, 0 failed, 0 error**（560s）；`check_quality` 四项 PASS；`mypy quantide` 479 文件无错；`--check-layout` 通过；`git diff --check` 干净。
- 抑制自查：本轮（4 个提交）净新增 0 处 `noqa` / `type: ignore` / `pragma: no cover`（移除了 2 处既有新增）；未改 `pyproject.toml` / `.flake8` / `scripts/check_quality.py`；token 未出现在 diff、日志或文档中。
- 发布分支：`codex/v05-003-multi-interval`，HEAD `bcb09bb`；未 push、未 merge、未打 tag、未部署。
- 阻塞/待维护者：B1（AC-5325）、B2（AC-5315）、B3（AC-5307 + 样本不一致）、B5（AC-5218 剩余预算）、B6（死分支，仅记录）、B7（AC-5323）、B4（52xx/53xx 无机器矩阵）。详见 RELEASE-READINESS §6。
