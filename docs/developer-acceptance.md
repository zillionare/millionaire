# 开发者使用与基础验收指南

本文档面向仓库开发者，而不是最终用户。

代码质量预算、三平台安装/测试、离线测试隔离及发布硬门禁见[代码质量与发布门禁](quality.md)。发布 CI 使用 `--runxfail` 并拒绝跳过，不能用下列普通 pytest 命令中的 xfail/skip 作为发布通过证据。

目标只有两个：

1. 说明本地如何启动和使用当前系统。
2. 说明在提交前，开发者至少应该完成哪些基础验收。

## 1. 适用范围

本文档覆盖当前仓库里最常见的两类开发动作：

1. 修改策略、交易链路或页面后，先在本地验证核心流程没有断。
2. 需要在不连接真实 Tushare、真实 qmt-gateway/QMT 的情况下，使用 stub 走通开发态纸面/仿真验证。

本文档不替代仓库中的测试用例和 CI 发布门禁；后者仍然是工程约束和发布态验收基线。

## 2. 环境准备

本项目使用标准 Python 虚拟环境（**不再使用 conda**）。

首次准备环境：

```bash
# 1. 创建虚拟环境（仅首次需要）
python3.13 -m venv .venv --prompt=millionaire-py3.13

# 2. 激活虚拟环境
source .venv/bin/activate

# 3. 安装 Poetry（如果尚未安装）
pip install poetry

# 4. 通过 Poetry（或 pip）安装包含 ML 与质量工具的完整开发依赖
poetry install -E ml30m --with dev,quality,test --without doc
# 或：python -m pip install -e '.[ml30m]' --group dev --group quality --group test
```

如果当前 shell 没有激活环境，则在命令前用 `.venv/bin/` 前缀直接调用（运行 pytest 时建议配合 `.venv/bin/python -m scripts.artifact_paths --run` 避免在根目录生成 `.pytest_cache`）：

```bash
.venv/bin/python -m pytest ...
.venv/bin/uvicorn quantide.app:app --reload
```

或者重新激活：

```bash
source .venv/bin/activate
```

开始验证前，默认你已经完成一次初始化，至少具备：

1. 可用的 `app_home`。
2. 已完成基础登录/初始化状态；管理员密码由初始化向导设置，系统不提供默认密码。
3. 仓库测试资产和本地 SQLite 可正常访问。

## 3. 本地启动方式

### 常规启动

```bash
uvicorn quantide.app:app --reload
```

或者使用仓库自带的启动脚本：

```bash
./start.sh
```

### 开发态 Stub 启动

源码 checkout 使用独立启动脚本（不再有 `--stub` 参数或 `QUANTIDE_ENABLE_DEV_STUBS` 开关）：

```bash
.venv/bin/python scripts/dev_stub_server.py --port 8130 --no-browser
```

或经由 Unix 辅助脚本转发：

```bash
./start.sh --stub
```

该脚本会：

1. 启动本地 gateway stub，并把隔离 profile 的 gateway 配置指向它。
2. 用 fixture-backed 数据替代默认 Tushare fetcher。
3. 在已完成初始化的前提下，开放开发态的 simulation/paper 链路；CE 不开放 live 链路。

注意：

1. 脚本使用一次性临时 profile 与行情目录，退出即删；显式目录只接受全新空目标，且不得位于源码 checkout 或用户符号链接之下。
2. 它依赖仓库内 `tests/` fixture，只适用于源码 checkout，不是安装 wheel 的运行依赖。
3. 系统维护页的"连接测试通过"只能说明表单里的地址可连通，不等于当前 runtime 已经切换到那套配置。

## 4. 提交前最小自动化验收

### 全量 release gate 与 v0.5 AC 矩阵

```bash
ce_artifacts=$(.venv/bin/python -m scripts.artifact_paths)
.venv/bin/python -m scripts.run_v05_acceptance \
  --junit "$ce_artifacts/quality/acceptance.xml" \
  --matrix-json "$ce_artifacts/quality/acceptance-matrix.json"
```

用途：执行已收集的 v0.5 全部验收测试节点（覆盖 `AC-50/52/53` 共 81 项、79 项有效，`AC-5224` 为编号跳空撤销、`AC-5325` 按 D-41 延至 v0.6）与 CE `release_gate` e2e 主链路（开启 `--strict-markers --runxfail --disable-socket`），并核验 JUnit 零失败/零 skip/零 xfail 及 `release_ready == True`。e2e 合成行情夹具会在 pytest 临时目录自动生成（无需手工维护 `tests/assets/synthetic/`，要求 0 skip）。

### 内置策略数值回归

涉及策略信号、因子、交易日历、撮合或账本时，按[内置策略数值回归](builtin-strategy-regression.md)选择用例。该页列出七个策略各自的正式基准、统一运行命令，以及如何从干净检出验收。

### 三模式一致性定向核查

```bash
.venv/bin/python -m scripts.artifact_paths --run .venv/bin/pytest tests/e2e/three_mode/test_ce_parity.py -q
```

用途：对同一个策略分别运行回测、Paper 和独立 HTTP 模拟柜台，比较订单、成交、持仓、现金和每日权益。柜台使用独立数据库，不依赖 QMT 或真实交易接口。用例包含零费用和非零费用的人工核算基准，以及重复提交、部分成交、撤单、柜台进程强制退出后恢复。详见[模拟柜台与一致性](simulated-counter.md)。

### 开发态 stub UI 流程核查

```bash
.venv/bin/python -m scripts.artifact_paths --run .venv/bin/pytest tests/e2e/web/test_dev_stub_mode.py -q
```

用途：确认开发态 stub 不是"只能启动"，而是真能支撑策略页、回测报告、转仿真和纸面交易入口路径。

## 5. 提交前最小手工验收

当改动涉及策略页、交易页、runtime 装配、gateway/tushare stub 或导航时，至少手工检查下面几项：

1. 使用 `QUANTIDE_ENABLE_DEV_STUBS=1` 启动后，日志能确认本地 stub 已启动；CE 不要求配置真实 live gateway。
2. 策略页能正常打开。已有已完成且采用显式 `next_open` 或日线 `cheat_on_close` 的回测报告时，官方内置且只用内置因子的策略按发布认证放行，用户策略或叠加外部因子时要求当前结构身份匹配的策略风洞 `PASS`。未通过风洞时应被门禁明确阻止并提示重检；"转实盘"在 CE 中应保持隐藏或不可用。
3. `/trade/simulation` 可访问。
4. `/trade/live` 在 CE 中返回明确的不可用响应（当前为 HTTP 503）。
5. 旧入口 `/strategy/live` 不得绕过 CE 的 live feature gate。
6. 如果本次改动涉及交易逻辑，至少再跑一次 backtest/paper parity 定向用例。

millionaire pro 专属的 gateway/live UI 合同用例使用 `private_only` marker，不能作为 CE 验收证据。需要验证这些共享内部实现时，必须显式启用 `QUANTIDE_ENABLE_EDITION_OVERRIDE=1 QUANTIDE_EDITION=zillionaire`；普通 CE 运行不应启动 live broker，也不应恢复持久化的 live runtime。

## 6. 如何理解"验收通过"

开发中最容易误读的是下面两件事：

1. `release_gate accuracy passing` 不等于"整个版本已经发布就绪"。它只说明当前已纳入 gate 的准确性链路通过。
2. `dev-stub manual flow passing` 不等于"真实生产 gateway 已完全验证"。它只说明 controlled stub 场景下的开发流程是通的。

因此，开发者应该同时关注三类证据：

1. release gate 是否通过。
2. backtest/paper parity 是否通过。
3. 本次改动影响到的手工 UI 流程是否可走通。

## 7. 结果去哪里看

1. 自动化结果首先看终端里的 pytest 输出。
2. CE parity 的人工现金与持仓基准在测试中明确列出，不从被测实现生成。
3. 三模式 parity 的测试入口在 `tests/e2e/three_mode/test_ce_parity.py`。
4. 发布态验收缺口与放行判断以 release gate 和 CI 结果为准。

如果你只想回答一个最小问题："我这次改动有没有把三模式主链路弄坏？"

优先顺序是：

1. 跑三模式 parity。
2. 跑受影响的 release gate 切片。
3. 用 dev-stub 手工走一遍受影响页面。
