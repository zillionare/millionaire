# AC-6008 / FR-6007 — 独立开发启动器与生产移除

Date: 2026-12-04 · 因子树 `millionaire-v06-002-factors`
依据：`.louke/project/specs/v0.6-002-v05-carryover/spec.md` FR-6007、
`acceptance.md` AC-6008、`interfaces.md` §5 / §8.3。
性质：**只改 `scripts/`、`tests/`、文档与非向导生产分支**。未改 002 主树正在改的向导
UI、未跨树删除仍被引用的 `config/dev_stubs.py`、未联网、未启停真实服务、未访问真实
数据、未发布/安装/暂存/提交/合并/部署。

## 0. 复审修正（两轮）

### 第一轮：目录所有权
旧实现只校验"目录位于 checkout 外"，复审用仓外仿造的已有 `quantide.db` 与含哨兵文件的
行情目录实证：前者字节被改、后者多 62 项（`ac6008-launcher-independent.ggCLsV/isolation.json`）。

### 第二轮：共享边界仍漏检
复审再次指出（`ac6008-isolation-reaccept.w3Sjvd/oracle.json`）：`_validate_targets`
接受**仓内新 profile** 与**用户 symlink 祖先下的新目标**。根因是 checkout / 父链检查没有
放进两个入口共享的边界。

### 最终设计（已实现）
- **只接受全新或空目录**：`_require_empty_target` 拒绝任何已存在的非空目标；按授权
  **取消"复用启动器自有目录"能力**，不建设通用所有权/凭证系统。
- **checkout 边界**：`_require_outside_checkout` 复用 `external_runtime_path`，把 checkout
  内路径统一转成 `DevStubDestinationError`（两个入口同一条错误）。
- **用户 symlink 祖先**：`_require_no_foreign_symlink` 逐段检查字面路径的符号链接，
  只放行系统临时目录 / artifact 根引入的别名（macOS `/var`→`/private/var`）。
- **同根/嵌套**：`_require_separate_roots` 用 `resolve()` 拒绝相同或互相嵌套。
- **默认全新临时目录**：无目录参数时 `TemporaryDirectory` 生成全新根、退出即删。
- **两个入口共享边界**：`_resolve_dirs`（CLI）与 `running_dev_stub` / `prepare_profile`
  （程序化）都先过同一 `_validate_targets`，且**早于任何 quantide import、gateway 启动、
  `db.init`、fixture 写入**；CLI 捕获后退出码 2。

## 1. 启动器交付

- `scripts/dev_stub_server.py`：不设置 `QUANTIDE_ENABLE_DEV_STUBS`、不 import
  `quantide.config.dev_stubs`，用隔离 profile 启动真实 `create_app`：
  1. 启动 `tests/e2e/support/gateway_stub.py` 的本地 gateway（仅回环）；
  2. 用 `tushare_stub.py` 的 fixture fetcher 替换 `tushare`；
  3. 用 `market_seed.py` 写入提交内 fixture 行情；
  4. 持久化指向该 stub 的 `AppState`（paper），禁用启动时联网的定时任务；
  5. 生成开发管理员 `admin/admin123`。
- `tests/e2e/web/test_dev_stub_server.py`：覆盖正常链路、默认临时目录、外部非空目录
  拒绝、仓内目标拒绝、用户 symlink 祖先拒绝、同根/嵌套拒绝、符号链接目标拒绝、
  非空目录不复用、CLI 拒绝零写入、旧 switch 不再启用生产 stub，且导入期不依赖生产
  `dev_stubs`。

## 2. 生产清理（本轮已完成：非向导 5 文件 + CLI + 文档）

### 非向导 5 文件
- `quantide/app_factory.py`：删 `ensure_dev_stubs_started` import 与调用。
- `quantide/config/settings.py`：删 `_apply_dev_stub_overrides`、`get_settings`/
  `get_tushare_token` 的 stub 分支、相关 import 与 `replace` 依赖。
- `quantide/data/models/stocks.py`：删 `StockList.load` 的 stub 强制刷新分支与 import。
- `quantide/service/init_wizard.py`：删 `get_feature_status` / `_is_gateway_available`
  的 stub 分支与 import。
- `quantide/web/pages/system/gateway.py`：删 `_build_dev_stub_notice`、其调用与 import。

清理后这 5 个文件对 `dev_stubs` 的引用数为 0。旧 `QUANTIDE_ENABLE_DEV_STUBS` 开关对这些
路径**不再生效**（开/关均不启用生产 stub）。

### CLI
- `quantide/cli.py`：移除 `--stub` 参数与 `os.environ["QUANTIDE_ENABLE_DEV_STUBS"]="1"`
  逻辑；`--help` 不再出现 `--stub`。源码开发改用 `scripts/dev_stub_server.py`。
- `start.sh`：`--stub` 改为 `exec python scripts/dev_stub_server.py --no-browser` 转发，
  保留源码辅助脚本的迁移路径（不再设置旧环境变量）。
- 契约用例：`tests/unit/quantide/test_cli.py` 改为断言 `--stub` 被拒（退出码 2、不设环境
  变量）与 `--help` 不含 `--stub`、仍含 `--host/--port/--reload/--open/--no-browser`。

### 文档（避开 README/图片）
- `docs/installation.md`：启动选项去掉 `--stub`；开发 stub 段改为
  `python scripts/dev_stub_server.py`，说明临时 profile 与空目录约束。
- `docs/developer-acceptance.md`：开发态启动段改为独立脚本，删除旧
  `QUANTIDE_ENABLE_DEV_STUBS=1 uvicorn ...` 说明。

## 3. 证据（已运行）

- `test_dev_stub_server.py`：**12 passed**（含仓内/用户 symlink 两种拒绝的零写入）。
- CLI/文档契约：`test_cli.py`（3）、`test_settings.py`、`test_v0204_b13_settings.py`、
  `test_fr_470_install.py`、`test_research_cli.py`、`test_native_launcher.py`、
  `test_v05_edition_boundary.py`：**64 passed**。
- 测试支撑去旧依赖（本片）：
  - `test_dev_stub_mode.py` + `test_http_broker_api.py`：**7 passed**。
  - `test_dev_stub_mode.py` + `test_dev_stub_server.py` + `test_http_broker_api.py` +
    `test_paper.py` + `test_gateway.py` + `test_smoke.py`：**25 passed**。
  - `test_paper.py` + `test_gateway.py` + `test_smoke.py` + `test_provider_web_isolation.py`：
    **11 passed**（1 deselected）。
- 复现两轮 oracle：
  - 外部已有 `quantide.db` / 含哨兵行情目录：两入口均拒绝，db sha256 不变、目录条目不变。
  - 仓内新目标：`DevStubDestinationError`，目录未创建。
  - 用户 symlink 祖先下新目标：`DevStubDestinationError`，目标与链接下均未创建。
- CLI 子进程：外部 profile 被拒、退出码 2、零写入；全新空目录：health 200。
- `python -m quantide.cli --help`：退出 0，help 无 `--stub`；从仓外 cwd 运行同样成功。
- 生产 `quantide.cli` 导入不加载 `scripts`/`tests`；构建的 wheel 不含 `scripts/`、`tests/`
  （`millionaire-0.3.1-py3-none-any.whl`，仓外产物目录）。
- `python -m scripts.check_quality`：四项全 PASS；`--check-layout`：passed。

## 4. 测试支撑去旧依赖（本片已完成）

新增 `tests/e2e/support/dev_doubles.py::running_dev_doubles`：显式启动 gateway stub +
fixture-backed Tushare，替代旧 `QUANTIDE_ENABLE_DEV_STUBS` 开关；不读环境变量。

- `tests/e2e/conftest.py`：删除 `dev_stubs` import 与 `reset_dev_stub_runtime_for_tests()`
  调用；`paper_session` 改为 `running_dev_doubles()` 包裹，`gateway_session` 保持
  `patched_tushare_fetcher()`。
- `tests/e2e/web/test_dev_stub_mode.py`：改为显式 doubles 驱动，**保留**登录、策略页、
  转仿真 PASS 门禁、CE 实盘 503、gateway 资产查询、fixture 股票列表、feature 状态等断言。
- `tests/e2e/http_integration/test_http_broker_api.py`：`api_client` 改为
  `patched_tushare_fetcher()` 包裹，删除开关与 `reset` 调用及多余 `monkeypatch` 参数。

## 5. 交接：向导组冲突部分（002 主树负责，本轮不改）

以下仍依赖旧开关/模块，属向导组，**不在本片改动**：

- 生产：`web/pages/init_wizard.py`、`wizard_step_views.py`、`wizard_components.py`、
  `wizard_layout.py`、`wizard_realtime.py`。
- 测试：`tests/e2e/web/test_init_wizard_flow.py`（dev-stub 步骤流）、
  `tests/unit/quantide/web/test_init_wizard.py`、
  `tests/unit/quantide/web/pages/test_v0204_b09_init_wizard_round2.py`、
  `test_v0204_b09_init_wizard_routes.py`（均 monkeypatch 向导模块的
  `dev_stubs_enabled`/`ensure_dev_stubs_started`）。

## 6. 删除模块与测试残留清单（联合快照时再落，本轮不执行）

向导组（002 主树正在改，仍引用 `config/dev_stubs.py`，**本轮不覆盖、不删除**）：
`web/pages/init_wizard.py`、`wizard_step_views.py`、`wizard_components.py`、
`wizard_layout.py`、`wizard_realtime.py` 的 `dev_stubs_enabled()` / `ensure_dev_stubs_started()`
分支。待该组清理完成后，联合快照统一处理：

- **模块**：删除 `quantide/config/dev_stubs.py`（当前仍被上述 5 个向导文件引用）。
- **测试**：
  - 删除 `tests/unit/quantide/config/test_dev_stubs.py`（整文件测被删模块）。
  - `tests/e2e/web/test_init_wizard_flow.py`、`tests/unit/quantide/web/test_init_wizard.py`、
    `tests/unit/quantide/web/pages/test_v0204_b09_init_wizard_round2.py`、
    `test_v0204_b09_init_wizard_routes.py`：移除 `dev_stubs` import 与向导分支的
    monkeypatch（随向导组一起改）。
  - `tests/e2e/web/test_dev_stub_mode.py`、`tests/e2e/conftest.py`、
    `tests/e2e/http_integration/test_http_broker_api.py`：**本片已改**为显式 doubles，
    不再依赖旧开关；删除模块后仍成立。
  - `tests/e2e/web/test_dev_stub_server.py`、`tests/unit/quantide/config/test_settings.py`
    已用字面量开关名/字符串断言，删除模块后仍成立。
- **文档**：`docs/roadmap.md` 的 `--stub` 待办可标记完成（本轮按约束未改）。

## 7. 最小可复跑命令（交主审）

全部使用仓外临时产物目录，不联网：

```bash
# 启动器 + 隔离（含两种拒绝零写入）
.venv/bin/python -m scripts.artifact_paths --run .venv/bin/python -m pytest \
  tests/e2e/web/test_dev_stub_server.py -q

# 测试支撑去旧依赖（显式 doubles）
.venv/bin/python -m scripts.artifact_paths --run .venv/bin/python -m pytest \
  tests/e2e/web/test_dev_stub_mode.py \
  tests/e2e/http_integration/test_http_broker_api.py \
  tests/e2e/test_paper.py tests/e2e/test_gateway.py tests/e2e/test_smoke.py -q

# CLI 契约（--stub 移除 + help）
.venv/bin/python -m scripts.artifact_paths --run .venv/bin/python -m pytest \
  tests/unit/quantide/test_cli.py -q

# 质量门禁 + 布局
.venv/bin/python -m scripts.artifact_paths --run .venv/bin/python -m scripts.check_quality
.venv/bin/python -m scripts.artifact_paths --check-layout
```

测试清单（本片相关）：`test_dev_stub_server.py`、`test_dev_stub_mode.py`、
`test_http_broker_api.py`、`test_paper.py`、`test_gateway.py`、`test_smoke.py`、
`test_cli.py`、`test_settings.py`、`test_v0204_b13_settings.py`、`test_fr_470_install.py`、
`test_research_cli.py`、`test_native_launcher.py`、`test_v05_edition_boundary.py`。

## 8. 边界

只改 `scripts/dev_stub_server.py`、`tests/e2e/support/dev_doubles.py`（新增）、
`tests/e2e/web/test_dev_stub_server.py`、`tests/e2e/web/test_dev_stub_mode.py`、
`tests/e2e/http_integration/test_http_broker_api.py`、`tests/e2e/conftest.py`、
`tests/unit/quantide/test_cli.py`、相关单测断言、`quantide/cli.py`、`start.sh`、
`docs/installation.md`、`docs/developer-acceptance.md`，以及清理 5 个非向导生产文件。
未改向导 UI 或其测试、未跨树删除仍被引用的 `config/dev_stubs.py`、未联网、未启停真实
服务、未安装/发布、未动 README/截图、未暂存/提交/合并/推送。
