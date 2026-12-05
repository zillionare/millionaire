# 第二轮补丁复验（两处红灯已修复，测试侧改动）

> 日期：2026-12-04
> 候选：`/private/tmp/millionaire/831ca92ccc30/ac6008/release-precheck3-082245/repo`
> 详细证据：同目录 `FIXES-ROUND2.md`、`repro/`（前后 XML + 探针）、`patches/fix-*.patch`
> 约束：只改仓外候选的 2 个测试文件；未改产品代码；未下载/安装；未暂存/提交/合并/推送/打标签/发布/部署；未接真实服务或外网。

## 1. 跨测试污染（4 红）——根因已定位并修复

**遗留进程状态**：`tests/conftest.py` 的 `db` fixture 是 session 作用域，`test_settings.py` 的 8 个用例
直接 `db["app_state"].upsert(...)` 且无 teardown。`get_settings()` 优先读该持久化行、优先于
`QUANTIDE_DATA_HOME`，于是后续用例 `resolve_data_home()` 拿到已删除的旧 data home，
读不到 parquet → 不写 `consistency_report.json` → 4 例断言失败。

探针 `repro/prove_pollution.py` 四步输出证实：写入行 → 解析变成 `stale-market`；删行 → 立即恢复 `victim-market`。

**修复**：`tests/unit/quantide/config/test_settings.py` 加模块级 autouse fixture，保存/恢复原 `app_state` 行
（不无条件删除，兼容 `web/conftest.py` 预置行；`delete` 包 try/except 处理 `NotFoundError`）。
未改 `tests/conftest.py`、未改 `db` 作用域、未改 `get_settings()` 优先级、未放宽任何断言。

**前后退出码**

| 组合 | 前 | 后 |
| --- | --- | --- |
| 污染用例 + 4 受害者 | EXIT=1（4 failed/7 passed） | EXIT=0（11 passed） |
| `config` + `data/datasets/test_minute_daily_consistency.py` | EXIT=1（4/86） | EXIT=0（90） |
| `config` + `data` | EXIT=1（4/1651） | EXIT=0（1655） |
| `config` + `data` + `factors` | EXIT=1（4/1749） | EXIT=0（1753） |
| `data` 单跑 / `config` 单跑 | 0（1575 / 18） | 0（1575 / 18） |

## 2. 001 e2e skip-reason 门禁——按原规则修测试标记

`tests/e2e/test_v06_skill_install.py:397` 的运行时 `pytest.skip("FIFO is a POSIX-only special file")`
改为同文件既有写法的 `@pytest.mark.skipif(os.name == "nt", reason="FIFO is a POSIX-only special file")`。
断言体未动，`_ALLOWED_SKIP_REASONS` 仍为 `()`，未 deselect。

| 命令 | 前 | 后 |
| --- | --- | --- |
| `pytest tests/quality/test_e2e_skip_reasons.py`（整仓） | EXIT=1（1 failed/1 passed） | EXIT=0（2 passed） |
| 同上，隔离副本单测例 | EXIT=1 | EXIT=0 |
| `pytest tests/quality` | EXIT=1（50/1） | EXIT=0（51 + 4 subtests） |
| `pytest tests/e2e/test_v06_skill_install.py` | 未单跑 | EXIT=0（29 passed） |

## 3. 修复后组合结果

10 份 XML：`raw_sum=7469`，**unique=6957，0 失败 / 0 错误 / 2 既有跳过**，全部 EXIT=0。
`mypy` 538 文件 0 错；`check_quality` 4/4 PASS；`--check-layout` 通过；候选根无生成物。

**计数口径**：主审的 9010 与此前 9014 都来自跨套件重复相加；唯一可复现口径是 unique testcase 数（6957）。

## 4. 本轮改动范围

仅 2 个测试文件（`tests/unit/quantide/config/test_settings.py`、`tests/e2e/test_v06_skill_install.py`），
产品代码哈希与 precheck3 完全一致。未重跑全量（按指示等 AC-5110 与安装器最终态收齐）。
