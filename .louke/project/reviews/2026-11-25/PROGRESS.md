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
