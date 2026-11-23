# 最小量化数据集与多 Provider 无损接入 — 测试与门禁计划（Test Plan）

- 状态：`Draft for implementation`。
- 关联：[主规格](spec.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)。

## 1. 测试分层与职责

| 层次 | 目录与运行约束 | 覆盖目标与核心证据 |
| --- | --- | --- |
| **L1 独立手算 Oracle** | `tests/ground_truth/`，纯离线，禁止调用生产 schema/风洞函数构造期望值 | 标准 schema 列与 dtype、`securities_on(d)` 上市区间、单位换算（股→手、元→千元）、30 分钟 bar 时间戳与午休边界、市场代码映射、缺失语义合法组合（对应 `AC-5203/5204/5205/5206`） |
| **L2 模块与安全隔离单测** | `tests/unit/quantide/data/datasets/`，`tmp_path` 隔离，`--disable-socket` | Provider 发现容错、启用键单市场与替换审计、并发注册 CAS、指纹失效、风洞 L1/L2/L3 逐项、容差边界、样本安装校验与幂等、aux 分区写入与读取优先级、CLI 信封与退出码、路径沙箱（对应 `AC-5201/5202/5204/5207/5208/5209/5210/5211/5212/5213/5214/5216/5220`） |
| **L3 跨组件流水线** | `tests/e2e/`，仅本机回环 | `provider init → check(FAIL) → 修复 → check(PASS) → register → sync` 子进程闭环；工作台 `data_provider` 会话（Mock OpenAI 兼容服务）三轮修复上限；向导 30 分钟线三档；消费侧完整性拒绝与市场路由（对应 `AC-5217/5218/5219/5221`） |
| **L4 关键变异** | `quantide/audit/mutations.py` 扩展 + `tests/quality/` | 植入“缺失填 0”“缺失填 1.0”“当前快照回填 ST”“单位不换算”“指纹不含样本集版本”“风洞在主进程执行”“注册不检查 PASS”“启用键按多市场合并”等语义变异，验证 100% 被对应断言杀死（对应 `AC-5203/5204/5208/5209/5211/5213`） |
| **L5 CLI/Skill、布局与体积门禁** | `tests/quality/` + 外部构建产物 | 全套 `--json` schema 与退出码、Skill 命令一致性、样本集单文件 ≤ 500 KB、`--check-layout`、`git diff --check`、`mkdocs build --strict`（对应 `AC-5215/5216/5219/5228`） |
| **L3b Web 数据源页** | `tests/e2e/web/` | “系统设置 → 数据源”按（数据集, 市场, 周期）渲染当前启用与五态徽章，启用与 CLI 写同一 `registry.json`，非 `PASS` 不可启用（对应 `AC-5222`） |
| **L3c 内置 Provider 夹具** | `tests/e2e/` + `tests/assets/datasets/` | Tushare/BaoStock 录制夹具跑完整风洞得 `PASS`；BaoStock 限价 `NOT_SUPPORTED`（对应 `AC-5225`） |
| **L6 真实源（周期）** | `tests/live/`，`live_data` marker，默认 deselect | Tushare/BaoStock 小样本经同一风洞跑通；不作为合并门禁 |

## 2. 核心金标准小样本设计

1. **schema 与缺失语义 8×4 表**：8 个数据集各 4 行，覆盖 `status=ok` 且有值、`status=suspended/no_permission/unpublished/not_applicable` 且为 `NULL`、非法 `status` 值、`status=ok` 但值为空（应判 `FAIL`）、额外扩展列（应放行）。手写期望判定，不用生产校验函数生成。
2. **单位换算 3×3 表**：3 只证券 × 3 天，供应商原始值为“股/元”，期望标准值为“手/千元”。手算 `volume / 100`、`amount / 1000`，选可精确表示的值，验证不引入浮点漂移。
3. **上市区间 5 只证券 × 3 时点**：
   - A：`list_date=2020-01-02`，无退市 → 三个时点都在；
   - B：`list_date=2020-01-02`，`delist_date=2024-06-03` → 2024-06-03 起不在；
   - C：`list_date=2024-06-03` → 之前不在；
   - D：`list_status="P"`（暂停上市）但未退市 → 仍算“上市状态”；
   - E：`delist_date` 恰为查询日 → 不在（`d < delist_date`）。
4. **30 分钟槽位表**：一个正常交易日 8 根 bar 的 `date`（收盘时刻）及其所属交易日；一个提前收盘日只到实际收盘槽位；一个午休跨越样本，验证 11:30 与 13:30 之间无 bar 且不缺槽告警。
5. **风洞容差边界表**：价格差 `0` 与 `1e-10`（PASS）、`1e-8`（FAIL）、`0.004`（FAIL，验证不放宽到 0.01 带）；成交量差 `1e-10`（PASS）、`1e-6`（FAIL）；成交额相对误差 `9e-7`（PASS）、`2e-6`（FAIL）。`1e-9` 是实现中的浮点护栏，不是业务容差，因此边界值本身不可表示，用例取明显内/外两侧。
6. **启用键表**：`st_status|SH|-` 与 `st_status|SZ|-` 可分别启用不同 Provider；同一 `st_status|SH|-` 二次启用触发替换与 `enable_history`；`bars:1d|SH|1d` 与 `bars:1d|SZ|1d` 互不影响。

## 3. 关键变异清单（L4）

- `MUT-5201（缺失填 0）`：把 `limit_price` 缺失写成 `0.0`，必须被 `AC-5203` 杀死。
- `MUT-5202（缺失填 1.0）`：把 `adj_factor` 缺失写成 `1.0`，必须被 `AC-5203` 杀死。
- `MUT-5203（当前快照回填 ST）`：用最新 `stock_list` 名称前缀判定历史 `is_st`，必须被 `AC-5211` 杀死。
- `MUT-5204（单位不换算）`：跳过“股→手”，必须被 `AC-5204` 杀死。
- `MUT-5205（指纹忽略样本集版本）`：`fingerprint` 不包含 `sample_version`，必须被 `AC-5208` 的 `STALE` 测试杀死。
- `MUT-5206（风洞在主进程执行）`：绕过 `run_isolated`，必须被 `AC-5213` 杀死。
- `MUT-5207（注册忽略风洞状态）`：`register` 不检查 `PASS`，必须被 `AC-5208` 杀死。
- `MUT-5208（启用键按多市场合并）`：把键改回 `dataset|SH,SZ|1d`，必须被 `AC-5209` 杀死。

## 4. 验证命令

```bash
PY=.venv/bin/python
ART=$($PY -m scripts.artifact_paths)

# 1. 离线单元、金标准与质量门禁反例
$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/ground_truth tests/unit tests/quality \
  --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost \
  --junitxml="$ART/junit-unit.xml"

# 2. 生产代码质量门禁
$PY -m scripts.artifact_paths --run $PY -m scripts.check_quality
$PY -m scripts.artifact_paths --run $PY -m mypy quantide

# 3. 严格文档构建
$PY -m scripts.artifact_paths --run .venv/bin/mkdocs build --strict --site-dir "$ART/site"

# 4. 仓库洁净度
$PY -m scripts.artifact_paths --check-layout
git --no-pager status --short
git --no-pager diff --check
```

## 5. 反例与边界

- 空结果必须带标准列：Provider 返回 `pl.DataFrame()` 或 `None` 均判 L1 `FAIL`。
- 交集为空：Provider 声明范围与样本集不相交时判 `INCONCLUSIVE`，不得判 `PASS`。
- 权限错误：`NoPermissionError` 必须映射为 `no_permission` 诊断，不得表现为“没有数据”或 `PASS`。
- 样本集篡改：任一文件 sha256 不符时 `sample install` 拒绝，风洞对该版本判 `STALE`。
- 超预算与超时：大输入超时或超内存判 `INCONCLUSIVE`（退出码 `4`）；小输入（单次请求 ≤ 500 行或黄金用例）超时判 `FAIL`（退出码 `3`），以覆盖死循环插件。
- 错误分类：九类错误各有一条用例，断言 `diagnostics[].code` 与退出码符合[接口契约 §5](interfaces.md#5-错误分类映射)；`no_permission` 不产出空数据 `PASS`。
- sync 门禁：未注册/`STALE` 的 Provider 执行 `sync` 被拒（退出码 4）；`--dataset`/`--market` 限定时不写其它 Provider 的键，输出 `not_enabled`。
- 指纹：单独修改样本文件内容但保持 `sample_version` 不变时，`provider check` 判 `STALE`（覆盖 `sample_digest`）。
- 注册表并发：两个进程同时注册同一 `provider_id` 时，后写者必须检测到指纹变化并重新校验，不得覆盖为 `PASS`。
- aux 与日线合并：按接口契约 §6.2 的四条规则判定——日线 `ok` 优先；日线 `unpublished` 让位于 aux 非空值；日线 `no_permission`/`not_applicable` 不被 aux 覆盖；日线无行时直接用 aux。
- L3 抽样确定性：同一 `(provider_id, sample_version, checker_version)` 两次运行抽到相同的 5 个交易日；换任一输入则种子变化。
- 单数据集 Provider 的 L3：只跑该数据集能独立判定的不变量，跨数据集项记 `NOT_APPLICABLE` 而不是 `FAIL`。
