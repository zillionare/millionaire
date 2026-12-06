# AC-5112：不兼容模型/插件版本的隔离（仓外最小候选补丁）

**最终验收（2026-12-04）：AC-5112 通过。** 主审已核对 001 原文件字节及无暂存差异，把修订的 **v2** 四个补丁应用到 001 工作区，逐文件与验收候选核对一致。下文记录的是早期 v1 候选历史，最终产物见 `/private/tmp/millionaire/86bf9d000c05/ac5112-v2/`。

独立验证：仅 latest 不兼容、仅不可变版本工件不兼容、两层都不兼容，三者均产生分层的结构化错误，解码器调用数为零；正常对照读一次。插件发现可区分不兼容版本和非法类型，保留其他插件与内置因子，用户源码不变。两个版本字段追加在数据类末尾，保持旧位置参数含义。候选与 001 工作区分别复跑 55 项（插件、模型格式和冻结 v1 后继升级）。证据：`ac5112-layer-reaccept.FzXA8w/oracle.json`、`001-tests.xml`。
权威树：`/Users/openclaw/workspace/millionaire` @ **HEAD `f4167f7`**（非 002 的 `8640041`）。
版本常量**已存在**：`quantide/storage_versions.py` 已有 `PLUGIN_API_VERSION = 1` 与
`MODEL_FORMAT_VERSION = 1`，补丁直接复用，**不新增重复版本事实**。

证据（仓外）：`/private/tmp/millionaire/86bf9d000c05/ac5112-evidence/`
（`01-plugins.patch`、`02-model-store.patch`、`03-tests-plugins.patch`、`04-tests-model.patch`、
`apply_ac5112.py`、`test_ac5112_model_format.py`、`test_plugins.py`、`_probe_model.py`、
`_probe_plugins.py`、`ac5112-green.xml`）。可复跑副本：`…/ac5112-fresh`（base 字节 + apply 脚本 + 测试）。

## 1. 基线文件哈希（001 @ f4167f7，供主审移入核对）

| 文件 | base 哈希 | 候选补丁后哈希 |
|---|---|---|
| `quantide/factors/plugins.py` | `b9b7d45de5dcae5d0224a6b5811ad8eaa5c4be9e1dd10dded9620cfd1287db29` | `cb00a5037b10ecab19f42e51ef96987eafc3dc7954ce9e8687e60bb7be366b19` |
| `quantide/service/model_store.py` | `73cf815622fd9ffb76e2e76b5d0916d6f76b55d278b16e5a02aaa7f880d10dcd` | `595a789b74df824fb99063b3c65add7170ce2663fb86198d6e8cd452ae5b903f` |
| `quantide/storage_versions.py`（不改） | `e2ef3c0a802fecf2d4aacf51879115f0062babc5ff370f3e14233f1098d74b61` | 同左 |

候选补丁哈希（`git apply` 到 pristine base 后两文件哈希等于上表“补丁后”）：
`01-plugins.patch` `b145aba6…`、`02-model-store.patch` `43f62ec4…`、
`03-tests-plugins.patch` `f6ec30b9…`、`04-tests-model.patch` `42fc032c…`。

## 2. 主审上一轮结论的更正

- 上一轮评审用的树是 002（`8640041`），常量判断有误；**权威树是 001 @ `f4167f7`**，
  `storage_versions.py` 已定义 `PLUGIN_API_VERSION`/`MODEL_FORMAT_VERSION = 1`。
- 主审已在 001 独立确认“5 红 1 绿”，并指出 **`load` 与 `load_ref` 各反序列化一次后返回
  format=999 的测试模型** —— 本补丁正是修复这两条解码路径（见 §3），而非仅让 `model=None` 通过。

## 3. 补丁内容（最小、复用现有常量与诊断结构）

### 3.1 插件（`quantide/factors/plugins.py`）
- `from quantide.storage_versions import PLUGIN_API_VERSION`（复用，不新建常量）。
- `SkippedFactorReason.INCOMPATIBLE = "Incompatible"`（复用现有结构化 skip 结构 `SkippedFactorEntry`）。
- `FactorPlugin.api_version: int = 1`（缺省 1，兼容既有 v0.5 插件）。
- `_validate_metadata`：`api_version` 类型严格（非 `int` 或 `bool` → `InvalidMetadata`）；
  `api_version > PLUGIN_API_VERSION` → `Incompatible`。
- worker/父进程传播：`_plugin_payload` 用 `asdict` 自动带 `api_version`；`_plugin_from_payload`
  用 `**data` 重建，字段随 payload 往返（`plugin_worker.py` 无需改）。
- 隔离与字节不变：`_scan_directory` 逐文件 skip（既有），只读 exec，绝不写回源码。

### 3.2 模型（`quantide/service/model_store.py`）
- `from quantide.storage_versions import MODEL_FORMAT_VERSION`（复用）。
- `ModelArtifact.model_format_version: int = MODEL_FORMAT_VERSION`。
- `ModelIncompatibleError(RuntimeError)`：`.to_dict()` 发出可消费结构化诊断
  （`reason="IncompatibleModelFormat"`、`model_key`、`model_format_version`、`supported_version`、`message`）。
- `ModelArtifact.check_format_compatible(data)`：**反序列化前**读 metadata；
  缺字段 = 旧 v1 默认（放行）；存在则必须为 `int`（非 bool）且等于 `MODEL_FORMAT_VERSION`，否则抛错。
- `ModelArtifact.check_compatible()`：对已解析 artifact 同规则校验。
- 三条能解码模型的路径全部先检查：
  - `load_ref`：读 metadata → `check_format_compatible` → 才 `pickle.load`。
  - `load`（latest 直读分支）：`meta.check_compatible()` → 才 `pickle.load`。
  - `_migrate_legacy_latest`（旧 latest 转存）：`check_format_compatible` → 才 `pickle.loads`；
    不兼容时记 warning 并跳过，不转存。
- 正常模型、缺字段旧模型、冻结 v1 fixture 均照常加载。

## 4. 红/绿证据（真实消费入口，只用自造普通 dict 工件 / 无害插件）

- **模型（`test_ac5112_model_format.py`，7 项）**：对 `load` 与 `load_ref` 各注入
  `model_format_version=999` 后均抛 `ModelIncompatibleError`，且 **pickle 解码调用数 = 0**
  （probe `_probe_model.py` 实测：`load RAISED … decoder calls after load: 0`、
  `load_ref RAISED … decoder calls after load_ref: 0`）；`"2"` 非整数拒绝；缺字段旧模型仍加载；
  旧 latest 转存路径不兼容时零解码跳过。
- **插件（`test_plugins.py` 新增 4 项）**：`api_version=999` → `Incompatible` 结构化 skip；
  `"2"`/`True` → `InvalidMetadata`；好插件与内置 `ma20_slope` 不受影响；注入前后源码字节全等。
- **红**：base（无补丁）上 `test_ac5112_model_format.py` 因缺 `ModelIncompatibleError` 收集即失败；
  插件 `api_version=999` 现为泛化 ImportError（构造期 TypeError），非结构化 `Incompatible`。
- **绿**：候选补丁副本 **153 passed**（含 `test_model_store`、`test_plugins`、
  `test_v06_baseline_upgrade` 冻结 v1、`test_lightgbm_1d`/`_model_store`、health、
  `test_v05_pit_and_labels`；`failures=0 errors=0 skipped=0`）。
- `ruff check` 与 `ruff format --check` 对改动文件全通过；apply 脚本幂等、二次运行字节不变。

## 5. 001 / 002 因子插件消费处变更交集清单

以 001 HEAD 字节与 002 工作树比对（消费面文件）：

| 文件 | 001 HEAD vs 002 | 备注 |
|---|---|---|
| `quantide/factors/plugins.py` | **完全相同** `b9b7d4…` | 本补丁同时适用于 002 |
| `quantide/factors/plugin_worker.py` | **完全相同** `b89c2b…` | 无需改 |
| `quantide/service/model_store.py` | **完全相同** `73cf81…` | 本补丁同时适用于 002 |
| `quantide/factors/registry.py` | 完全相同 `7fe1c0…` | — |
| `quantide/service/factor_wind_tunnel.py` | 完全相同 `606289…` | — |
| `quantide/service/factor_study.py` | 完全相同 `d144fc…` | — |
| `quantide/factors/minute_factors.py` | 完全相同 `ef286e…` | — |
| `quantide/storage_versions.py` | **仅 001 有**；002 **无该模块、无 `PLUGIN_API_VERSION`/`MODEL_FORMAT_VERSION`** | 002 若采用本补丁需先引入 `storage_versions.py`（或等价常量），否则 `from quantide.storage_versions import …` 失败 |

结论：补丁对两树插件/模型消费代码**逐字节同源**；唯一交集差异是 **002 缺 `storage_versions.py`**，
移植到 002 时必须一并带入该常量模块（不在本片跨树写入）。

## 6. 最小复跑命令

```bash
VENV=/Users/openclaw/workspace/millionaire/.venv/bin/python
EV=/private/tmp/millionaire/86bf9d000c05/ac5112-evidence
PC=/private/tmp/millionaire/86bf9d000c05/ac5112-fresh   # base+apply+测试副本
# 1) 在 pristine 001 base 上逐个 git apply（也可 git apply "$EV"/0*.patch）
cd /Users/openclaw/workspace/millionaire
for p in "$EV"/0*.patch; do git apply --check "$p"; done   # 预检
for p in "$EV"/0*.patch; do git apply "$p"; done            # 应用
# 2) 绿：候选副本全量定向
cd "$PC" && PYTHONPATH="$PC" "$VENV" -m pytest -p no:cacheprovider -q \
  tests/unit/quantide/service/test_ac5112_model_format.py \
  tests/unit/quantide/service/test_model_store.py \
  tests/unit/quantide/factors/test_plugins.py \
  tests/unit/quantide/data/test_v06_baseline_upgrade.py \
  tests/unit/quantide/strategies/example/test_lightgbm_1d_model_store.py \
  tests/unit/quantide/strategies/example/test_lightgbm_1d.py \
  tests/unit/quantide/strategies/test_v05_pit_and_labels.py \
  tests/unit/quantide/service/test_health.py
# 3) 解码零调用探针
cd "$PC" && PYTHONPATH="$PC" "$VENV" _probe_model.py
```

## 7. 边界
- 未改 001 工作树（`plugins.py`/`model_store.py` 与 HEAD 逐字节一致，`git diff` 为空；
  本轮曾误将绝对路径 diff 应用回工作树，已 `git checkout` 还原并核对哈希=HEAD）。
- 未改等号定价、CE 实盘权限、已验语义；未触真实服务/账户/数据/README/图片。
- 只用自造普通 dict 工件与无害插件，未执行任何外来模型；未暂存/提交/合并/推送/打标签/发布/部署。
