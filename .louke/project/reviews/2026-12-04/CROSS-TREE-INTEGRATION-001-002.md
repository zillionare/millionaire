# 001 × 002 跨树集成影响清单（只读）

> 日期：2026-12-04
> 范围：`/Users/openclaw/workspace/millionaire`（`codex/v06-001-versioned-upgrade-foundation`，HEAD `f4167f7`，工作区脏）
> × `/Users/openclaw/workspace/millionaire-v06-002`（`codex/v06-002-v05-carryover`，HEAD `8640041`，工作区脏）
> 性质：只读盘点 + 仓外离线 smoke。**未**合并、未暂存、未提交、未推送、未打标签、未发布、未部署，
> 未启动/停止真实服务，未写任何生产文件，未改动 README/图片。

## 0. 结论摘要

| 类别 | 数量 | 处置 |
| --- | --- | --- |
| 真正同文件冲突 | 2 | `DECISIONS.md` 语义独立、机械冲突（两边都在文件尾追加）；`tests/e2e/support/system_settings_session.py` 需人工合并（001 的 pairing 修复 + 002 的 minute30 模板键） |
| 同名不同文件的假冲突 | 1 | `quantide/service/init_wizard.py`（001）vs `quantide/web/pages/init_wizard.py`（002） |
| 真不兼容（行为级） | 3 | ①001 启动存储门禁拒绝"预置损坏夹具的 config 目录"；②001 的 `test_init_wizard_data_home.py` 按 dev-stub 向导编写；③002 的 `factor_audit` 记录形状校验让 CLI `factor list` 由 OK 变为 ERROR |
| 纯增量、无冲突 | 其余 | 001 新增 `quantide/migrations/`、`service/cli_envelope.py`、`health.py`、各 `*_cli.py`；002 新增 `service/baostock_usage.py`、`web/components/baostock_usage.py` |

离线合并快照（仓外）：`/private/tmp/millionaire/831ca92ccc30/ac6008/merged/`（001 工作区 + 002 全部改动，共享文件用 `git merge-file` 三方合并）。

## 1. 同文件重叠（真实交集）

两侧"已改文件"集合：001 = 120 个路径（工作区 111 + 已提交 9，去重），002 = 51 个。精确交集只有 2 个：

| 路径 | 001 改动性质 | 002 改动性质 | 判定 |
| --- | --- | --- | --- |
| `.louke/project/reviews/2026-11-24/DECISIONS.md` | 追加 `D-51`（文档发布面测试收窄） | 追加 4 条"已由 AC-60xx 收口"回填 | 机械冲突、语义独立。`git merge-file` 报 1 处冲突；两块都保留后无标记（`cross/d_resolved.md`，324 行），`D-51` 与 `AC-6009 收口` 均在 |
| `tests/e2e/support/system_settings_session.py` | `open_system_settings_client` 增加 `market_home.mkdir()` + `pair_new_data_home()` + `_seed_market_data()`（首次安装外部数据根先配对再落盘） | 只在 `_SYNC_STATUS_TEMPLATE` 增加 6 个 `minute30_*` 键 | 必须人工合并，但两侧改动块不重叠；三方合并零冲突，结果同时含 001 的配对逻辑与 002 的 minute30 键（`cross/merged_sess.py`）。**注意**：早期用陈旧基线合并会把 001 的配对逻辑丢掉，表现为 `StartupStorageError: 存储 profile 不完整`，已复现并纠正 |

同名不同文件（不是冲突）：`quantide/service/init_wizard.py`（001：数据目录配对/`WorkspaceDirectories`）与 `quantide/web/pages/init_wizard.py`（002：向导 UI 去 dev-stub）。两者无 import 竞争，`save_runtime_config` 签名两侧一致（`(home, host, port, prefix, *, factor_dir, strategy_dir)`），002 的三个调用点（`web/pages/init_wizard.py:282`、`system/directories.py:78`、`system/network.py:80`）在 001 下仍成立。

## 2. 同文件不同功能的增量（按功能域）

### 2.1 应用启动 / 存储门禁（001 独占）
- 001：`quantide/app.py::_guard_storage`（先只读判定再取实例锁，再判定一次）、`quantide/app_factory.py::_initialization_profile/_create_app_impl`、`quantide/migrations/{startup,initialize,pairing,profile,...}.py`（新包）、`quantide/core/instance_guard.py`（`InstanceGuard`/`live_guard`/`release_instance_guard`）、`quantide/data/sqlite.py::open_existing/_bind`、`quantide/service/health.py`（`/api/health` 快照）。
- 002：无任何启动/存储改动。002 的 `/api/health` 断言只检查 `status_code == 200`（`tests/e2e/web/test_init_wizard_data_sources.py:285`、`test_factor_picker_corruption_page.py:85`），不锁定 body 键；实测 002 body = `['edition','pid','status']`，001/合并 = 7 键超集，无 002 断言会因此失败。
- 探针：`probe_health_shape.py` → 两侧均 200；`probe_merged.py` P1/P2 → 合并树 `create_app` 正常、health 7 键。

### 2.2 CLI / 研究回测（001 独占）
- 001：`quantide/cli.py` 新增 `doctor`/`migrate`/`backup`/`restore`/`upgrade`/`skill` 子命令；把 `envelope`/`envelope_json`/`json_safe` 迁到 `quantide/service/cli_envelope.py`，但 `research_cli` 仍 `from ... import` 并在 `__all__` 保留，`provider_cli`/`strategy_cli` 的 `from quantide.service.research_cli import envelope` 仍可用。
- 002：未改 `cli.py`、`research_cli.py`、`provider_cli.py`、`strategy_cli.py`（HEAD 哈希与基线一致：`research_cli.py=65607d70`、`cli.py=87f99bea`）。
- 探针：`probe_merged.py` P5 → 合并树 `envelope.__module__ == quantide.service.cli_envelope`、`schema_version 1.0`；`quantide.cli` 导入正常。
- 唯一"同文件不同功能"风险点：001 的 `cli.py` 仍保留 `--stub`（`quantide/cli.py:673`、`:753`），002 的 `cli.py` 也有（`:502`、`:576`）且未被本树修改 —— AC-6008 的"移除 `--stub`"属另一专线，两树此刻一致，不构成冲突。

### 2.3 归因 / 策略报告（002 独占，001 完全未触碰）
- 002：`service/strategy_reports.py`（`_protected_fingerprints` 返回 `(set, complete)`、`_state_protection`/`_live_protection`）、`service/strategy_runtime.py`、`service/runtime_state.py`（`is_live_mode`）、`config/features.py`（新增 `is_live_mode`）、`core/runtime/modes.py`。
- 001：`git status` 与 `8640041..HEAD` 均不含 `attribution*.py`、`strategy_reports.py`、`research_backtest.py`。
- 探针：`probe_modes.py` → 两侧 `live/Live/ LIVE ` 都降级为 `paper`，`paper/backtest` 不变（合并树同结果）。

### 2.4 因子风洞 / 因子选择器（002 独占 + 一处行为外溢）
- 002：`service/factor_audit.py`（`_load_records` 形状校验、`factor_wind_tunnel_badges` 单次读取）、`web/components/factor_picker.py`（`_RECORD_READ_ERRORS` 降级）、`data/datasets/readiness.py`（`provider_registry_corrupt`）。
- 001：`factor_audit.py`、`factor_picker.py`、`readiness.py` 均未改（HEAD 哈希与基线一致）。
- 探针：`probe_factors_seeded.py` → 两侧 `/factors/`、`/factors/bias_5`、`/strategy/presets` 均 200；截断 JSON 下 001 `/strategy/presets` 500、002 200（002 的改进）。

### 2.5 初始化向导（002 独占）
- 002：`web/pages/{init_wizard,wizard_sync,wizard_step_views,wizard_components,wizard_layout,wizard_realtime,wizard_runtime,wizard_state}.py`、`web/static/init-wizard-progress.js`、`service/baostock_usage.py`、`web/components/baostock_usage.py`。
- 001：上述 8 个向导模块 **HEAD 哈希与 002 完全一致**（`bb60703a/d716dc6d/41ae9b00/c0b7e4f3/d50b88b6/8ffc4508/468e4f8f/2a53e346`），001 工作区也未改它们 → 002 的向导改动可整块叠加，无冲突。
- 001 侧的向导相关改动只在 `service/init_wizard.py`（数据目录配对），与 002 的 UI 层正交。

## 3. 真不兼容（需联合预检决策）

### I-1 001 启动门禁拒绝"启动前就存在损坏夹具"的 config 目录
- 现象：合并树上，两个 002 e2e 用例失败；002 单树通过；把 002 向导 6 个模块回退成 HEAD 后仍失败 → 与 002 向导无关，纯 001 门禁。
- 根因：`quantide/migrations/initialize.py::fresh_directory_refusal` 只允许 `BOOTSTRAP_FILE_NAMES = {.session-key, .session-key.lock, .quantide.pid}` + 自己的初始化锁；`providers/registry.json` / `wind-tunnel-records.json` 属"未知内容"，`inspect_startup_profile` 抛 `StartupStorageError: profile 目录已有未知内容，不能当作全新环境启动`。
- 受影响用例：
  - `tests/e2e/web/test_init_wizard_data_sources.py::test_provider_registry_corruption_is_reported_by_a_real_server_process`（AC-6009 证据）
  - `tests/e2e/web/test_factor_picker_corruption_page.py::test_corrupt_records_degrade_the_real_picker_page_and_gate`（AC-6011 证据）
- 最小探针：`probe_boot2.py`（真实子进程 `uvicorn` + `create_app`）→ 002 `STILL RUNNING ok`，合并树 `rc:1 StartupStorageError`；`probe_boot_records.py` 同结论。
- 最小修复（已验）：测试里先完成一次真实建档（`create_app` + `save_runtime_config` + `/api/health`），再写入损坏夹具，然后重启子进程。`merged_fixprobe/` 打补丁后 `12 passed`。
- 判定：**测试夹具顺序问题，不是产品行为回退**。AC-6009/AC-6011 的行为（诊断码、降级、字节不变）在合并树上仍成立（`probe_registry_after_init.py`、`probe_picker2.py` 均通过）。

### I-2 001 新增的 `test_init_wizard_data_home.py` 按 dev-stub 向导编写
- 现象：合并树失败、`merged_revert6008`（把 002 向导回退成 HEAD）通过 → 002 的"完成页必须真实下载"改动让该用例失效。
- 根因：该用例在 step 6 之后直接 `POST /init-wizard/complete` 并断言跳转；002 的 `handle_complete` 要求 `init_completed`，而真实下载是后台线程 + SSE，必须等 `completed` 后才置位。
- 现状：已把调用序列改成"step 7 → `/download` → 轮询 SSE → `/complete`"并加 `AccessClient` patch，合并树仍失败（`sync.progress=0`、`completed=False`，120s 未推进），说明除序列外还有数据目录/环境变量耦合（该用例自建 `app_config_dir`，而下载链走 `get_data_home()` 环境变量），需要 001 负责人确认改写口径。
- 判定：**待联合预检处理**，不要在 002 侧改这个文件（属 001 新增文件）。

### I-3 002 的记录形状校验让 CLI `factor list` 由 OK 变 ERROR
- 现象（同一份"结构合法但字段类型错"的记录：`{"factors": {"bias_5": {"check_items": "not-a-list"}}}`）：

  | 输入 | 001 `factor list --json` | 002 |
  | --- | --- | --- |
  | 健康记录 | rc 0 / OK | rc 0 / OK |
  | 字段类型错 | rc 0 / OK（徽章 STALE） | rc 2 / ERROR |
  | 截断 JSON | rc 2 / ERROR | rc 2 / ERROR |

- 根因：002 的 `factor_audit._load_records` 新增 `_RECORD_LIST_FIELDS` 形状校验，`research_cli.list_factors`（002 未改）逐个调用 `factor_wind_tunnel_badge()`，异常冒泡到 CLI 顶层。
- 判定：这是 AC-6011 的**有意收紧**（展示面降级只覆盖 picker，CLI 属"读账本"路径），但与 001 的行为差异需在联合预检里明确记录：`factor list` 是展示型命令，失败即拒绝是否可接受，需维护者确认；若要求降级，应改为 `factor_wind_tunnel_badges` + 单条降级，而不是回退校验。

## 4. 文件哈希（供联合预检核对取用）

### 001 侧（`git hash-object`，前 12 位）
| 文件 | 哈希 |
| --- | --- |
| `quantide/app_factory.py` | `25e6bd4ea3d7` |
| `quantide/cli.py` | `e6a3d5ba78da` |
| `quantide/service/init_wizard.py` | `46357b3a5011` |
| `quantide/service/research_cli.py` | `3994f2987405` |
| `quantide/service/cli_envelope.py` | `ff6fdae0d53d` |
| `quantide/data/sqlite.py` | `56e06c1628e1` |
| `quantide/app.py` | `515c3b772b1a` |
| `quantide/core/instance_guard.py` | `2ce93c0d5698` |
| `quantide/config/server_address.py` | `402da0a78050` |
| `quantide/__init__.py` | `65c5edb0d41e`（0.6.0） |
| `pyproject.toml` | `4f7f327be619`（0.6.0） |
| `tests/e2e/support/system_settings_session.py` | `36e365034ce8` |
| `.louke/project/reviews/2026-11-24/DECISIONS.md` | `53a6db55bcea` |

### 002 侧（当前工作区）
| 文件 | 哈希 |
| --- | --- |
| `quantide/web/pages/init_wizard.py` | `75d8f415b0b4` |
| `quantide/web/pages/wizard_sync.py` | `e3ba0859205c` |
| `quantide/web/pages/wizard_step_views.py` | `f350935ff0f2` |
| `quantide/web/pages/wizard_components.py` | `507542270bb5` |
| `quantide/web/pages/wizard_layout.py` | `afb179428974` |
| `quantide/web/pages/wizard_realtime.py` | `489f5f6c667d` |
| `quantide/web/pages/wizard_runtime.py` | `742565717761` |
| `quantide/web/pages/wizard_state.py` | `9cec2ad39eb0` |
| `quantide/service/baostock_usage.py` | `42902a9841a5` |
| `quantide/web/components/baostock_usage.py` | `e58a324ba8ea` |
| `quantide/service/factor_audit.py` | `7b3d93c96fbf` |
| `quantide/service/strategy_reports.py` | `14568fbfaa1a` |
| `quantide/service/strategy_runtime.py` | `6adcccf50f35` |
| `quantide/service/runtime_state.py` | `92743194dea9` |
| `quantide/config/features.py` | `37f71a7a7fda` |
| `quantide/core/runtime/modes.py` | `bd794d096c8a` |
| `quantide/data/datasets/readiness.py` | `8198f054b450` |
| `quantide/web/components/factor_picker.py` | `80134dc7a843` |
| `quantide/web/pages/system/datasource.py` | `3bc9a5b0adaa` |
| `tests/e2e/support/system_settings_session.py` | `3c5a451afaec` |
| `tests/e2e/support/init_wizard_session.py` | `aeeee1d2c6b7` |
| `.louke/project/reviews/2026-11-24/DECISIONS.md` | `9f4aef7a7cd9` |

### 向导模块（两树 HEAD 相同，002 工作区即上表）
`init_wizard=bb60703a`、`wizard_sync=d716dc6d`、`wizard_step_views=41ae9b00`、`wizard_components=c0b7e4f3`、`wizard_layout=d50b88b6`、`wizard_realtime=8ffc4508`、`wizard_runtime=468e4f8f`、`wizard_state=2a53e346`。

### 其它版本面
| 文件 | 001 | 002 |
| --- | --- | --- |
| `quantide/__init__.py` | 0.6.0 | 0.3.1（未改） |
| `pyproject.toml` | 0.6.0 | 0.3.1（未改） |
| `README.md` | `cdee500e2734`（改） | 未改 |
| `mkdocs.yml` | `3e14ead1e971`（改） | 未改 |
| `tests/quality/test_v05_release_surface.py` | 3 个测试（D-51 收窄） | 4 个测试（基线，未改） |

## 5. 仓外离线 smoke（合并快照，全部 `QUANTIDE_CONFIG_HOME`/`QUANTIDE_DATA_HOME` 指向 `/private/tmp/...`）

| 套件 | 结果 | 备注 |
| --- | --- | --- |
| `tests/unit/quantide/web` + `tests/unit/quantide/service` | **4693 passed / 2 skipped** | 与两树各自的绿色基线一致 |
| `tests/unit/quantide/data` + `config` + `test_cli.py` + `test_startup_storage.py` + `test_v0204_b08_app_factory.py` | 1686 passed / 2 failed | 2 个失败均为合并目录缺 `start.sh`（`test_fr_470_install`、`test_settings` 的 `Path("start.sh").exists()`）；拷入后 `2 passed` |
| `tests/e2e/web`（全量） | 61 passed / 3 failed | 3 个失败 = I-1（2 个）+ I-2（1 个），见 §3 |
| `tests/e2e/test_upgrade_cli_e2e.py` + `tests/e2e/web/test_health_readiness.py` + `tests/e2e/test_v06_migrate_apply_entry.py` | 20 passed | 001 新增的启动/迁移/健康面在合并树可用 |
| `tests/e2e/web/test_init_wizard_data_home.py` | 1 passed / 1 failed | 失败项即 I-2；通过项为"拒绝未配对旧目录" |
| `tests/e2e/web/test_dev_stub_mode.py` + `test_wizard_no_dev_stubs.py` | 16 passed | 002 的 AC-6008 回归在合并树仍绿 |
| 向导相关单测（`test_init_wizard.py`、`test_v0204_b13_init_wizard.py`、routes/round2/helpers） | 188 passed | 002 已清理的 stub 用例在合并树同样通过 |
| `tests/quality/test_v05_release_surface.py` | 3 passed | 取 001 的 D-51 版本；需 `README.md`/`mkdocs.yml`/`docs/assets` 齐备 |
| `tests/quality/test_v06_release_surface.py` + `test_readiness.py` | 41 passed | — |

行为探针（`/private/tmp/millionaire/831ca92ccc30/ac6008/*.py`，均带 `signal.alarm` 或子进程超时，全部有界退出）：
`probe_merged.py`（建档/health/向导 step5/配对/envelope/徽章）、`probe_merged2.py`（完成态拒改根目录/corrupt 诊断/shared session helper）、`probe_boot2.py`、`probe_boot_records.py`（I-1）、`probe_registry_after_init.py`、`probe_picker2.py`（AC-6011 降级）、`probe_modes.py`（AC-6012）、`probe_cli_matrix.py`（I-3）、`probe_health_shape.py`。

## 6. 建议的联合预检顺序（提速用）

1. 先取 001 的 `pyproject.toml`/`__init__.py`（0.6.0）与 `tests/quality/test_v05_release_surface.py`；不要取 002 的 4 测试版本。
2. `system_settings_session.py` 用三方合并结果（001 配对逻辑 + 002 minute30 键），别用任何一侧整份覆盖。
3. `DECISIONS.md` 两块都保留（D-51 + AC 回填），无标记。
4. 002 的 8 个向导模块 + `baostock_usage` 整块叠加；001 的 `service/init_wizard.py` 不动。
5. 联合跑之前先按 I-1 的"先建档后写损坏夹具"改两个 002 e2e 用例（只改测试，不改产品）；I-2 交 001 负责人改写；I-3 需维护者确认 `factor list` 的失败语义。
6. 合并树里保留 `start.sh`、`README.md`、`mkdocs.yml`、`docs/assets/`，否则 `tests/unit/quantide/config` 与 `tests/quality` 会出现与环境无关的失败。

## 7. 本次未做

- 未构建混合发布包、未生成安装器、未跑 `mkdocs build`。
- 未跨树写任何生产文件；所有产物在 `/private/tmp/millionaire/831ca92ccc30/ac6008/`。
- 未修改 001 树（只读 + `git hash-object`/`git show`/`git merge-file`）；002 树只新增本文件。
- 未处理 `millionaire-v06-002-factors` / `-parity` 两棵兄弟树（仅确认它们仍带完整 dev-stub 分支、`factors` 树 `cli.py` 已无 `--stub`），留给因子/成交专线自评。
