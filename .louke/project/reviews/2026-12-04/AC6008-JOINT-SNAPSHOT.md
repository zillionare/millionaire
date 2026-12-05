# AC-6008 / FR-6007 — 联合预检快照（仓外，修正版）

Date: 2026-12-04 · 生成者：因子树会话（`millionaire-v06-002-factors`）
性质：**只在仓外临时目录生成可复现快照与补丁；不合并、不跨树覆盖、不暂存/提交/推送/发布。**
未联网、未启停真实服务、未访问真实数据；服务/doubles 全部隔离在临时目录。

## 0. 修正：上一版整文件替换 `cli.py` 引入 AC6004 半套

上一版快照（`ac6008-joint-snapshot/`，保留供审计）**整文件覆盖**因子树 `quantide/cli.py`，
把 AC6004 的 `--remove-source-interval` / `--expected-snapshot` 参数及其对
`backtest_run_payload(remove_source_interval=...)` 的调用带进了以 002 主树为底的组合；
而 002 主树 `research_cli.backtest_run_payload` 无该参数 ⇒ 普通回测在参数绑定即
`TypeError: unexpected keyword argument 'remove_source_interval'`。

独立证据（保留原样）：`ac6008-joint-independent.78akfk/backtest.log`、`oracle.json`
（`ordinary_cli.exit=1`、`unexpected_keyword=true`）。

**根因**：AC6008 只应移除 `--stub`；AC6004 的 CLI 改动是另一条专线，不能随整文件替换进入。
**修法**：`cli.py` 改为**增量**——以 002 主树为底，只删两处 `--stub` 片段，不带 AC6004。

## 1. 干净快照位置与可复现性

- 快照根：`/private/tmp/millionaire/64ee9db29116/ac6008-joint-clean/`
- 基线：**002 主树已实现向导改动**（`millionaire-v06-002` @ `8640041`）→ `rsync` 源码
  （排除 `.git`/`.venv`/根 `data`/构建产物/`*.db`/`.sesskey`；`quantide/data` 源码包保留）。
- 覆盖：因子树 **AC6008-only 子集**（21 个整文件 + `cli.py` 增量 + 2 个向导测试增量）。
- 删除：`quantide/config/dev_stubs.py`、`tests/unit/quantide/config/test_dev_stubs.py`。
- 只含源码与已提交 fixture，无运行时 `*.db`/`.sesskey`/`.venv`/`.git`。
- **自加载**：仓外 cwd + `PYTHONPATH=快照` 时 `quantide`/`cli` 均来自快照，因子树泄漏模块 `[]`。

清单文件（随快照）：

- `AC6008-REBUILD-MANIFEST.txt`：OVERLAY / INCREMENT / DELETE 三类动作 + 最终 sha256。
- `AC6008-SNAPSHOT-FILES.sha256`：快照全部 2004 个文件哈希（`shasum -c` 全 OK）。

## 2. 两棵树的可重建清单（AC6008-only 视图）

**基线与来源**

| 树 | worktree | 分支 | HEAD | 角色 |
|----|----------|------|------|------|
| 002 主树 | `millionaire-v06-002` | `codex/v06-002-v05-carryover` | `8640041` | 底座（向导 + `all_shsz` 已实现） |
| 因子树 | `millionaire-v06-002-factors` | `codex/v06-002-factor-plugins` | `8640041` | AC6008 来源 |

**动作分类**

- **OVERLAY（21，整文件，均与因子树源哈希一致）**：
  `start.sh`、`scripts/dev_stub_server.py`、`tests/e2e/support/dev_doubles.py`、
  `tests/e2e/web/test_dev_stub_server.py`、`tests/e2e/web/test_dev_stub_mode.py`、
  `tests/e2e/conftest.py`、`tests/e2e/http_integration/test_http_broker_api.py`、
  `tests/unit/quantide/test_cli.py`、`quantide/app_factory.py`、`quantide/config/settings.py`、
  `quantide/data/models/stocks.py`、`quantide/service/init_wizard.py`、
  `quantide/web/pages/system/gateway.py`、`tests/unit/quantide/config/test_settings.py`、
  `tests/unit/quantide/config/test_v0204_b13_settings.py`、
  `tests/unit/quantide/data/models/test_stocks.py`、
  `tests/unit/quantide/service/test_v0204_b13_init_wizard.py`、
  `tests/unit/quantide/test_v0204_b08_app_factory.py`、
  `tests/unit/quantide/web/pages/system/test_gateway.py`、
  `docs/installation.md`、`docs/developer-acceptance.md`。
- **INCREMENT（3）**：
  - `quantide/cli.py`：002 主树 − `--stub` 参数 − `args.stub` 环境变量分支。
    补丁 `AC6008-cli-increment.patch`（24 行，**0 处** AC6004 引用）。
  - `tests/unit/quantide/web/test_wizard_no_dev_stubs.py`：`DEV_STUBS_ENV_VAR` 改字面量。
  - `tests/e2e/web/test_init_wizard_flow.py`：旧开关改字面量、删 `reset_dev_stub_runtime_for_tests()`。
  - 后两者补丁 `AC6008-residual-removal.patch`（对 002 主树 `patch --dry-run` 通过）。
- **DELETE（2）**：`quantide/config/dev_stubs.py`、`tests/unit/quantide/config/test_dev_stubs.py`。

## 3. 两种视图的范围（明确区分）

- **AC6008-only 视图（本快照）**：只含 stub 退役 + 独立启动器 + 显式 doubles + CLI `--stub`
  移除 + 5 个非向导生产文件清理。**不含** AC6004（严格源周期消融、`--remove-source-interval`、
  `--expected-snapshot`、`ablation_strict`/`ablation_contract`/`decision_attribution`、
  `research_backtest`/`research_cli` 的消融改动、相关策略/UI/测试）。
  验证：快照 `quantide/*.py` 中 `remove_source_interval` 提及为 **0**。
- **全部功能联合视图**：AC6008-only 视图 **+** 因子树其余专线（AC6004 等）。二者对
  `quantide/cli.py` 的差异仅是 AC6004 的两组参数；对 `research_cli.py`/`research_backtest.py`
  等则整文件来自因子树。`quantide/service/factor_audit.py` 是唯一双改文件（002 顶部记录校验 /
  因子 675 行后消融追加，区域不重叠，联合时取并集）。

## 4. 行为验收（干净快照内，均为真实运行）

- **真实普通 CLI backtest**（非 `--help`，仓外行情/配置）：
  `python -m quantide.cli backtest run --strategy DualMAStrategy --params {} --start 2024-02-01 --end 2024-02-29 --json`
  ⇒ **exit 0**，输出完整 `"command": "backtest.run"` 信封、`portfolio_id`、equity_curve。
  证据：`backtest-clean.log`；harness：`run_real_backtest.py`（种子 fixture 行情 → 设
  `QUANTIDE_DATA_HOME`/`QUANTIDE_CONFIG_HOME` → 子进程跑真实 CLI）。
- **独立启动器**：`scripts/dev_stub_server.py --help` exit 0；隔离测试
  `test_dev_stub_server.py` **12 passed**（含仓内/用户 symlink 两拒绝零写入）。
- **CLI 契约**：`--help` exit 0 且无 `--stub`；`--stub` exit 2。
- **向导 / all_shsz / CE 回归**：`test_wizard_no_dev_stubs`、`test_init_wizard`、
  `test_baostock_all_shsz_lifecycle`、`test_gateway`（CE 503）等合计
  **160 passed, 1 deselected**；`test_research_cli` + `test_cli` **16 passed**。
- **生产包零旧分支**：从快照构建 wheel（仓外 `clean-dist/`）不含 `scripts/`、`tests/`、
  `dev_stubs.py`；`quantide/*.py` 中 `dev_stub` 与 `remove_source_interval` 提及均为 **[]**。
- **质量门禁**：`scripts.check_quality` 四项全 PASS；`artifact_paths --check-layout` passed。

## 5. 最小可复跑命令

```bash
SNAP=/private/tmp/millionaire/64ee9db29116/ac6008-joint-clean
VENV=/Users/openclaw/workspace/millionaire/.venv/bin/python
# 真实普通 CLI backtest（仓外行情/配置）
"$VENV" /private/tmp/millionaire/64ee9db29116/run_real_backtest.py "$SNAP" /tmp/ac6008-bt "$VENV"
# 相关回归
cd "$SNAP" && PYTHONPATH="$SNAP" "$VENV" -m pytest \
  tests/e2e/web/test_dev_stub_server.py tests/e2e/web/test_dev_stub_mode.py \
  tests/e2e/http_integration/test_http_broker_api.py tests/e2e/test_paper.py \
  tests/e2e/test_gateway.py tests/e2e/test_smoke.py tests/unit/quantide/test_cli.py \
  tests/unit/quantide/test_research_cli.py tests/unit/quantide/config/test_settings.py \
  tests/unit/quantide/config/test_v0204_b13_settings.py tests/unit/quantide/data/models/test_stocks.py \
  tests/unit/quantide/service/test_v0204_b13_init_wizard.py tests/unit/quantide/test_v0204_b08_app_factory.py \
  tests/unit/quantide/web/pages/system/test_gateway.py tests/unit/quantide/web/test_wizard_no_dev_stubs.py \
  tests/e2e/web/test_baostock_all_shsz_lifecycle.py tests/unit/quantide/web/test_init_wizard.py \
  -q -p no:cacheprovider
```

## 6. 联合视图尚缺 / 交主审

1. 两树尚未合入同一 commit；本快照为工作区拼装，非 git 历史。
2. 002 主树的 5 个非向导文件仍 `import dev_stubs`，需用 AC6008 版本替换（本快照已覆盖）。
3. `quantide/service/factor_audit.py` 双改需人工确认后取并集。
4. `docs/roadmap.md` 的 `--stub` 待办需在联合后标记完成。
5. **AC6004 专线**：其 CLI/`research_cli`/`research_backtest` 等改动不得混入 AC6008 快照；
   联合全部功能时再单独并入，并重跑普通回测回归。

**最终落实顺序**：002 向导组 → AC6008-only 子集（OVERLAY 21 + `cli.py` 增量 + 残留补丁 +
删模块）→ 验证真实回测/启动器/向导/CE → 再并入 AC6004 全部功能视图 → 合并 `factor_audit.py`
→ 全量回归 + 门禁 + 布局 → 统一提交。
