# 代码质量与发布门禁

本流程参考 `~/workspace/tracks` 的 `.flake8`、`pyproject.toml`、pre-commit、CI 发布依赖，以及 D-17/D-18 的“先验证、再重构”和外部依赖三层验证规则。本仓库使用相同的工具分工，未引入 Tracks 运行时或 Agent 编排依赖。

## 固定要求

| 范围 | 工具/规则 | 上限或要求 |
| --- | --- | --- |
| 认知复杂度 | Flake8 + flake8-cognitive-complexity / CCR001 | 每函数 ≤15 |
| 代码复用 | Pylint / R0801 | 禁止超过 5 行的相同代码块；忽略注释、文档、导入和签名 |
| 生产文件长度 | Pylint / C0302 | 每文件 ≤1000 物理行 |
| 代码行宽 | Ruff / E501 | ≤100 字符，适用 Ruff 原生的 URL 等例外规则 |
| 方法规模 | Pylint / R0915 | ≤50 条语句 |
| 局部变量 | Pylint / R0914 | ≤15 个 |
| 常规 lint | Ruff | 保留 pyproject 中的 E/F/W/I/B/UP/D 检查 |
| 前端静态负载 | `scripts.check_web_payload` | 共享 head 压缩后 ≤700 KB；单个页面模块的引用集合 ≤1100 KB；单文件压缩后 ≤400 KB、原始 ≤4 MB |
| 静态资源交付 | e2e `test_static_delivery` | 页面与 `/static` 资源必须按 `Accept-Encoding` 压缩；带版本的 vendor 资源必须可长期缓存，304 继承同一缓存策略 |
| 单元测试覆盖率 | pytest-cov | ≥80%，保留原有覆盖率门槛 |
| 发布验收 | pytest + JUnit 校验 | 非空、全通过、没有 skip/xfail |

“复用率”没有可靠的通用百分比定义，因此按 Tracks 的重复代码规则约束复用；不把 `100%-复制率` 当成复用率。领域相同的逻辑应提取到具有明确归属的模块，不要为了压低数字制造没有职责边界的通用工具集合。

完整生产检查范围是 `quantide/**/*.py` 与 `scripts/**/*.py`。扫描器显式枚举文件，包含没有 `__init__.py` 的命名空间目录，避免 Pylint只递归普通包而漏掉 `quantide/service/`。重复检测始终比较完整生产代码，即使当前提交只修改一个文件。

前端静态负载由 `python -m scripts.check_web_payload` 单独计量：它渲染 FastHTML/monsterui/主题注入的共享 head，再合并各页面模块引用的 `/static` 资源与图表等可选包，按 gzip 后字节数比对预算。这里的“页面模块”是静态引用集合，不是浏览器渲染后的逐页总字节数：一个页面可能组合多个模块，运行时拼接的 URL 也不在扫描范围内；预算用于尽早发现大体积库或全局 CSS，真实交付契约由 e2e 测试保证。任一模块引用集合超出预算、单个文件过大、引用路径不存在都会失败；因此新增 1 MB 级前端库或全局引入大体积 CSS 会在质量门禁而不是用户网络里暴露。压缩、缓存与 304/范围请求约定由 `tests/e2e/web/test_static_delivery.py` 和 `tests/unit/quantide/web/test_static_assets.py` 约束：移除 `GZipMiddleware`、错误标记无版本 vendor 文件或让 304 丢失缓存头都会失败。

测试代码不承担生产代码的认知复杂度、文件大小和方法预算，避免为满足指标拆散行为断言；测试通过率、断网隔离和验收报告仍由 CI 严格控制。

不设置历史基线、不按现有最大值放宽阈值、不自动忽略历史超标项。认知复杂度检查禁用 noqa 豁免。其他质量配置和局部 suppression 的变更需要代码审查，不能以添加 ignore/exclude 替代重构。

## 安装与本地使用

要求 Python 3.13。质量工具的精确版本在 `pyproject.toml` 的 quality 组，Poetry 与 PEP 735 分组保持一致；`poetry.lock`、`uv.lock` 一并提交。

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[ml30m]' --group dev --group quality --group test
python -m pre_commit install
```

Windows 激活命令为 `.venv\Scripts\Activate.ps1`。Poetry 用户可用 `poetry install -E ml30m --with dev,quality,test --without doc`。

```bash
# 与 CI 完全相同；非零退出码即不通过
python -m scripts.check_quality

# 验证门禁确实拒绝复杂代码、复制、大文件、长行、不合格验收报告、未绑定矩阵节点与无故 skip/xfail
python -m unittest discover -s tests/quality -v
```

提交前保持项目虚拟环境已激活，pre-commit 的本地检查使用该环境中的 Python。Ruff 自动格式化和 MyPy hook 保留。MyPy 使用项目虚拟环境内固定的 1.20.2 版本，检查整个 `quantide`，不要求 `tests`、`scripts` 的函数具备类型声明。它们即使被开发入口间接导入，也只向生产检查提供接口信息；这两个模块范围内的类型错误单独豁免，`quantide` 调用端仍受严格检查。生产质量 hook 不运行测试，允许 Red-Green-Refactor 中先提交失败的测试；生产代码提交仍须满足结构预算。

结果默认保存在系统临时产物目录的 `quality/quality.json`，包括工具版本、完整文件数、源码和配置摘要、每项检查退出码及原始输出。工具缺失、版本不匹配、扫描超时、源码清单为空均失败；一个工具失败后仍执行其他扫描以提供完整反馈。这些产物及 `.louke` 审查材料不进入 CE 发布产物。

运行 `python -m scripts.artifact_paths` 查看产物根目录，使用 `--run` 自动配置工具缓存与覆盖率数据路径；完整约定见[仓库布局](project-layout.md)。根目录生成物也属于质量门禁。

七个 CE 内置策略的按需数值回归另见[内置策略数值回归](builtin-strategy-regression.md)：只有独立预期与真实回测逐项匹配才能报告该场景通过，不能用风洞、历史报告或两次相同的生产输出替代。

### 内置因子发布门禁

单元测试遍历 `FEATURE_COLS` 和 `MINUTE_FACTOR_IDS`，用离线样本执行真实因子风洞；逐项要求 `PASS`，分钟因子还必须有冷、热两个分支的扰动证据。任一失败或证据不足都不能发布。因子实现或风洞代码变更时，先运行 `tests/unit/quantide/audit/test_builtin_release.py` 和 `tests/unit/quantide/factors/test_minute_plugin_discovery.py`。确认每个因子通过并审查实现变更后，才可用校验给出的摘要更新 `quantide/service/factor_qualification.py` 中的 `_RELEASE_DIGEST`，再完整重跑。该摘要用于展示发布验证，不向用户本地风洞账本写入任何记录。

## 日常 CI

`.github/workflows/ci.yml` 是 PR、分支 push、手工及 release 共用入口：

1. `quality`：安装精确版本的工具，运行门禁反例，执行完整生产质量扫描、`python -m mypy quantide` 类型检查、严格构建用户文档并执行 `python -m scripts.artifact_paths --check-layout` 根目录布局校验。
2. `tests (ubuntu-latest)`、`tests (macos-latest)`、`tests (windows-latest)`：Python 3.13，构建 wheel/sdist 并验证 CE 内容，安装构建的 wheel 和 ML extra，在源码目录之外检查已安装 CLI/应用，再运行全部单元测试及 80% 覆盖率门禁。macOS 安装 LightGBM 所需的 OpenMP。三个平台不互相提前取消。Windows 全量单测与两条真实 CLI 旅程的 job 总预算为 45 分钟；单测 60 秒、旅程 300 秒和子 CLI 120 秒的独立期限仍分别执行。
3. `acceptance`：运行 `python -m scripts.run_v05_acceptance`，在同一命令下以 `--strict-markers --runxfail --disable-socket` 执行全部 v0.5 AC 绑定节点与 CE `release_gate` e2e 测试（`synthetic_assets_dir` 实时生成合成行情夹具，要求 0 skip），随后通过 `scripts.check_test_results` 解析 JUnit（拒绝空执行、失败、错误、skip 和 xfail）并输出 `acceptance-matrix.json` 校验 `v05` scope 共 81 项 / 79 项有效全数覆盖（`AC-5224` 撤销、`AC-5325` 延至 v0.6）且 `release_ready == True`。
4. `installers / installer (...)`：分别构建并实际验收 `macos-arm64`、`ubuntu-amd64`、`windows-x64` 安装包。macOS 仅支持 Apple Silicon，不再构建 Intel 包；macOS 同时构建双击安装的 `.pkg` 与脚本安装的 `.tar.gz`，两个产物分别执行完整的安装、重启恢复、覆盖升级与卸载保留数据验收。

`.github/workflows/docs.yml` 在 `main`/`master` push 或手动触发时严格构建文档并部署 GitHub Pages。站点构建必须自包含，不依赖外部字体主机；分支文档未合并到默认分支前不会自动上线。

日常单元测试与验收使用 pytest-socket 阻止外网，仅允许本地回环地址与 Unix socket，供本地 gateway stub/事件循环使用。日常 CI 不读取 Tushare 密钥。未 mock 的真实请求应修复测试隔离，不能依靠真实服务恰好可用使单测通过。

默认分支的 `protect-main` 规则已由维护者启用：上述八个检查均为 required，来源限定为 GitHub Actions；要求通过 PR 合并且分支与默认分支保持最新，禁止强推和删除。仓库文件不能替代 GitHub 服务端规则；修改 job 名称时需同步检查 required 名称，避免阻塞合并。

## 外部数据与发布

采用 Tracks 的三层机制：日常离线检查、周期真实验证、发布硬门禁。

- `.github/workflows/nightly.yml` 每周一 UTC 03:00 跑完整回归和真实 Tushare 小样本检查，也支持手工运行。未配置 token 时真实源用例明确输出 `LIVE_SKIPPED: missing TUSHARE_TOKEN`；该周期检查不是合并凭据门槛。
- `.github/workflows/release.yml` 响应 `v*` tag，也允许手工运行完整预检（不发布）。先对同一个 ref 的源码调用完整 CI，并调用严格真实数据检查；只有二者都成功，`publish` 才运行。
- tag 必须等于 `v` 加 pyproject 包版本；发布 job 下载同次 CI 已安装和测试的 `package-ubuntu-latest` 产物，再次校验后创建 GitHub Release，不重新构建另一份未测试的包；配置了 `PYPI_API_TOKEN` 时额外发布 PyPI。
- tag 的真实数据检查缺凭据时失败；空报告、全跳过、xfail 都不能放行。

GitHub Actions secrets：

| secret | 用途 |
| --- | --- |
| `TUSHARE_TOKEN` | 每周/发版的真实源小样本检查；发版必需 |
| `PYPI_API_TOKEN` | 可选；配置后发布 PyPI |

密钥从环境变量读取，不写入仓库或 SDK token 文件，不进入质量报告。本机环境变量不会自动上传为 GitHub secret。本仓库的 TUSHARE_TOKEN 已配置在 GitHub 的 `CI` environment；真实源 job 显式绑定该环境，也允许手工执行严格验证。

```bash
# 本机显式执行真实源检查；要求已设置 TUSHARE_TOKEN
ce_artifacts=$(python -m scripts.artifact_paths)
QUANTIDE_REQUIRE_LIVE_DATA=1 python -m pytest tests/live -m live_data \
  --runxfail --timeout=30 --junitxml="$ce_artifacts/quality/live-data.xml"
python -m scripts.check_test_results "$ce_artifacts/quality/live-data.xml"
```

真实源检查只读取 2024-01-02 至 2024-01-03 的 SSE 日历和 `000001.SZ` 日线，不下单、不抓取全市场，也不声称验证全部 Tushare 权限、BaoStock/Tencent 覆盖或三平台长期运行。QMT 真机测试不作为 CE 发布条件。

## 重构与证据

原有大模块已按交易事务、意图对账、数据覆盖、任务生命周期、策略配置及页面组件拆分；预算保持上表数值，不使用历史豁免。质量扫描、单元覆盖率和严格验收均需要在最终源码重新执行，结果不能复用到后续修改的 wheel 或安装器。

`.louke/project/reviews/2026-11-02/REPORT.md` 保留原始审查事实；实施结果和尚未验证的运行边界记录在同目录的 `IMPLEMENTATION.md`。多交易日无人值守和真实系统断电验收需要单独的现场证据；自动进程重启测试不替代这些证据。

原生安装门禁还会实际创建控制器，操作启停按钮、检查浏览器目标地址，并验证关闭窗口后后台服务继续运行；升级与默认卸载必须保留用户扩展。macOS 使用原生 Cocoa 菜单栏控件，验收驱动其菜单动作，并在退出已安装控件前后核对后台服务 PID 不变；原生菜单由单独登录任务启动，退出不触发后台服务停止或重启。Windows 构建原生 NotifyIcon 托盘程序，安装器创建登录启动快捷方式；验收直接加载发布程序集并驱动托盘菜单，检查启停、网页/日志目标、单实例与退出后服务 PID 不变。
