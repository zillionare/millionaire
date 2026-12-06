# v0.5-002 / v0.5-003 夜间自主实现计划（2026-11-24）

维护者（Aaron）已批准：v0.5-001 收尾完成（本地分支 `codex/v05-review-fixes-20261118`，HEAD `15fea20`，未合并未推送），夜间由 AWS Quick（协调）+ Claude Code（`napi/dsf`，实现）自主推进 v0.5-002 与 v0.5-003。本文件是执行约定，执行中的进度写 `PROGRESS.md`，自行拍板的决定写 `DECISIONS.md`（同目录）。

## 1. 输入

- v0.5-002：`.louke/project/specs/v0.5-002-data-sources/story.md`（已定稿）
- v0.5-003：`.louke/project/specs/v0.5-003-multi-interval-strategies/story.md`（已定稿）
- 文档结构参照 `.louke/project/specs/v0.5-001-ai-factor-release/`（spec / acceptance / interfaces / test-plan）
- 仓库规则：`AGENTS.md`、`docs/quality.md`
- 未处理的 P2：`.louke/project/reviews/2026-11-23/V0.5-001-CLOSURE-REVIEW.md`

## 2. 顺序与里程碑（每个里程碑一次或多次提交）

1. **M1 002 文档**：在 `codex/v05-002-data-sources`（从 `15fea20` 拉出）写 spec.md / acceptance.md / interfaces.md / test-plan.md。
2. **M2 002 文档评审**：用 neon 评审（见 §4），据评审修订；我方逐条对照 story，冲突处以 story 为准。提交 `docs(specs): ...`。
3. **M3 002 实现**：按 test-plan 分批实现，每批带测试，门禁全过后提交。优先级：数据集 Protocol 与标准 schema → 样本集（plaintext parquet + case 标签，近 3 年滚动层 + 历史事件层）与 `millionaire sample install` → 数据风洞 L1/L2/L3 与 PASS/FAIL/INCONCLUSIVE/STALE → `millionaire provider init/check/register/sync` → 工作台复用（`artifact_kind=data_provider`）→ init 向导 30m 三选项 → Skill `skills/millionaire-provider-authoring/SKILL.md` → 文档。
4. **M4 003 文档**：在 `codex/v05-003-multi-interval`（从 002 最新提交拉出）写四份文档，同样用 neon 评审后提交。
5. **M5 003 实现**：重命名（`LightGBM1DStrategy` / `LightGBM30mStrategy` / 新增 `LightGBM1MStrategy`，约 30 个文件）→ 30m 标签（次日首根 30m bar 开盘卖出）与截面 top-k → 策略风洞 S1–S5（复用 v0.4-001 `audit/future.py`、`mutations.py`、`cutoffs.py`、`audit/account.py`，超卖=FAIL）→ 仿真准入需当前指纹 PASS → `millionaire strategy init/check` → Skill `millionaire-strategy-authoring` → 文档。

一晚做不完是预期之内；按顺序推进，卡住的步骤写入 PROGRESS 后先做不依赖它的部分。

## 3. 已确认的默认决定

- 分支：002 从 `15fea20` 拉 `codex/v05-002-data-sources`；003 从 002 最新提交拉 `codex/v05-003-multi-interval`。**只本地提交，不 push、不 merge、不打 tag、不部署。**
- 联网：BaoStock 与 Tushare 都可用于**生成样本集**；Tushare token 只从仓库外的本机文件读取（见 Claude Code 任务说明），**不得写入仓库、日志、测试、提交信息或 PROGRESS/DECISIONS**。测试一律离线（用 `tests/assets/` 固定样本或桩）。
- 文档评审：neon 评审 + 对照 story 自查后直接进入实现，不等维护者。由我们自行拍板之处记入 `DECISIONS.md`（编号、背景、选择、理由、可逆性）。只有当决定会推翻已定稿 story 时才停下等维护者，其余继续。
- v0.5-003 三处推断全部采纳：(a) T+1 可卖性按成交时刻判断；(b) 旧 30m 均线逻辑改为规则模板；(c) 风洞非 PASS 的策略仍可回测，只是不能进入仿真。
- P2 与 2026-11-23 遗留小问题：只顺手修落在 002/003 本来就要改的文件里的；其余不动。
- 早上 08:00（Asia/Tokyo）由 AWS Quick 向维护者汇报。

## 4. 模型与工具

- 实现、长会话、工具调用：`napi/dsf`（默认）。
- 文档评审 / 大文件阅读：`napi/gemini-4-neon`，**只做单轮问答**，把文件内容通过 stdin 传入，例如：
  `cat story.md spec.md acceptance.md | claude -p "<评审要求>" --model napi/gemini-4-neon`
  遇到 `Function call is missing a thought_signature` 就改为纯 stdin 单轮或切回 dsf。
- 不覆盖 `ANTHROPIC_BASE_URL` / `ANTHROPIC_API_KEY`，不传 Anthropic 原始模型名，不改网关配置。
- 遇到 `All target providers failed` 或 502：重试一次；持续失败写入 PROGRESS 并停止当前步骤。

## 5. 质量与提交约定

- 每次提交前：`PATH="$PWD/.venv/bin:$PATH"` 下运行 `python -m scripts.check_quality`、`python -m mypy quantide`、相关测试（经 `python -m scripts.artifact_paths --run ...`）、`python -m scripts.artifact_paths --check-layout`、`git diff --check`；里程碑结束时跑全量 `tests/unit` 与 `tests/quality`。
- 提交使用 `PATH="$PWD/.venv/bin:$PATH" git commit`，让 pre-commit 正常运行；**禁止 `--no-verify`**。
- 不放宽任何门禁；不新增 `noqa` / `type: ignore` / `pragma: no cover`；不改 `pyproject.toml` / `.flake8` / `scripts/check_quality.py` 的阈值。
- 运行时数据、下载缓存、日志、报告一律在 `python -m scripts.artifact_paths` 给出的目录，不进检出目录。随仓库提交的样本集放在 spec 规定的位置，体积受 `check-added-large-files` 约束——不得绕过；超限时在 DECISIONS 记录方案（例如精简样本行数或改为安装时下载）。
- 英文 conventional commits；按主题拆分。

## 6. PROGRESS.md 格式

每到一个里程碑或遇到阻塞时追加一条：

```
## <YYYY-MM-DD HH:MM JST> <里程碑/步骤>
- 状态：完成 / 进行中 / 阻塞
- 提交：<hash 标题>（若有）
- 检查：<实际运行的检查与结果摘要>
- 下一步：...
- 阻塞/待维护者：...
```
