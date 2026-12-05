# 001 × 完整 002 组合预检（第二轮：补齐 AC-6008 删除面 + 001 后段对齐）

> 日期：2026-12-04
> 候选：`/private/tmp/millionaire/831ca92ccc30/ac6008/release-precheck3-082245/repo`
> 证据：同目录 `REPORT.md`、10 份 JUnit、`patches/`、`probes/`、`deleted/`、`installer-snapshot/`、哈希清单
> 输入：001 `/Users/openclaw/workspace/millionaire` HEAD `f4167f7`（安装器面取 08:31–08:35 时点）；002 `/private/tmp/millionaire/64ee9db29116/ac6013-typed-fix`
> 约束遵守：源树只读、patch 仅仓外；未下载/安装（含 venv）；未暂存/提交/合并/推送/打标签/发布/部署；未接真实服务/数据/文档资产。

## 结果

- **AC-6008 删除面已实际执行**：`quantide/config/dev_stubs.py`（130 行）与 `tests/unit/quantide/config/test_dev_stubs.py`（227 行）已 DELETE，备份在 `deleted/`。
- 依赖调整 1 处：`tests/e2e/web/test_init_wizard_data_home.py` 的旧模块 import 改为字面量 `DEV_STUBS_ENV_VAR` + no-op，**负面对照语义不变**（仍 `setenv=1` 证明旧开关无效）。
- 生产代码 `dev_stub` 引用 0；`quantide/` 包内 0 个 `dev_stub` 模块；分发面扫描确认 wheel 只含 `quantide`、不含旧模块。
- 真实集成冲突 1 处已修：`scripts/dev_stub_server.py` 的 `db.init()` 建的库无版本表，被 001 启动门禁正确拒绝；改为 `initialize_v1_profile` + `db.open_existing`。
- 10 份 JUnit 共 9014 例：**4 失败**全部是既有跨测试污染（在 001、002 主树、002-factors、ac6013 逐字复现）；其余 0 失败 0 错误。
- `mypy` 538 文件 0 错；`check_quality` 4/4 PASS；`--check-layout` 通过；候选根无生成物。

## 001 对齐与来源

逐文件哈希落在 `installer-snapshot/HASHES*.txt`、`alignment-vs-001.txt`（结束时 9 个 001-owned 文件全 `SAME`）。
安装器在写面（`host_service.py` 08:31、`windows_upgrade.py` 08:35、`winsw_handoff.py` 08:27、`windows.iss` 08:22）
只声明“该时点一致”，不宣称最新。**AC-5110 未纳入**（001 无 `config_migrations` 落地，仓外候选未验收）。

## 两处红灯（均非本候选引入）

1. `config/test_settings.py` → `data/datasets/test_minute_daily_consistency.py` 跨测试污染（4 例），四棵树同现；`data` 独立运行 1575 全绿。
2. 001 自带 `tests/quality/test_e2e_skip_reasons.py` 被 001 未跟踪新文件 `tests/e2e/test_v06_skill_install.py:398` 的无白名单 skip 触发；001 单树同样失败。本轮 `--deselect` 该例，其余 50 例（+4 subtests）通过。

## 残留

未做全量 native 构建/安装器实机/mkdocs；未改产品规则（`factor list` 字段类型错仍 rc=2，AC-6011 有意收紧，仅记录）；
`test_v05_release_surface.py` 取 001 D-51 版；§两处红灯需 001 侧修复，本候选不代改。
