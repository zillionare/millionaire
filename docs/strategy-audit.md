# 策略与因子审计

本页说明源码树中的本地离线审计入口（面向底层算子、变异与验收矩阵；日常策略与数据源上线门禁请使用[策略风洞](strategy-wind-tunnel.md)、[因子风洞机制](wind-tunnel.md)与[数据风洞](data-wind-tunnel.md)）。审计提供可复现证据，不证明任意程序不存在错误，也不构成收益保证。审计默认只读：不触发真实交易、不修改用户账户、不自动执行报告中的文本或 AI 修复建议。

原生安装包是否包含同一审计入口，以 Release 产物和实际命令为准；本页命令面向源码 checkout 或已包含 `quantide.audit` 的安装环境。

## 四类证据

1. **未来扰动**：在多个截断点把晚于截断点的输入替换为合法零值、极端值或随机值，要求截断点前的输出逐位一致。无实际变更、无未来行或无有效输出时返回 `INCONCLUSIVE`，不合成 `PASS`。
2. **统计对照**：随机因子与同日置换标签给出零 IC 分布；合成市场按预注册种子和目标 IC 恢复 Pearson 与 Rank IC。样本量不足或置信区间覆盖零时返回 `INCONCLUSIVE`，不能换种子重试。
3. **独立 oracle 与账户不变量**：3×10 人工表、独立账本、T+1、费用、拒单和 `client_order_id` 幂等使用不依赖生产函数的期望值。
4. **关键变异**：覆盖 27 项内置核心、因子（`MUT-50xx`）、数据集/Provider（`MUT-52xx`）及 30m 策略/门禁（`MUT-53xx`）变异——包括未来 shift、全样本标准化、未来选股池、跨证券滚动、T+1 提前解锁、漏费用/重复费用、周期覆盖、归因符号和多期链接错误等，必须被对应断言杀死；导入崩溃不计为杀死。

## 命令入口

对已注册因子生成 JSON 报告：

```bash
python -m quantide.audit ma20_slope \
  --panel <日线面板.parquet或csv> \
  --cutoff 2024-06-28 \
  --output <产物目录>/factor-audit.json
```

运行全部关键变异：

```bash
python -m quantide.audit.mutations
python -m quantide.audit.mutations --json
```

收集验收证据并查看矩阵（v0.5 全量验收请优先使用 `python -m scripts.run_v05_acceptance`，另见[开发者验收](developer-acceptance.md)与[代码质量](quality.md)）：

```bash
python -m quantide.audit.acceptance --scope v05 --json \
  --results <junit.xml>
```

命令按 `covered` / `mapped` / `deferred` / `withdrawn` 统计（例如 v0.5-002 跳号撤销项 `AC-5224` 标 `withdrawn`，延后至 v0.6 的 `AC-5325` 标 `deferred`，不计入已覆盖率）；未提供 `--results` 时只显示映射关系，不会默认把条目标成 `covered`。只有证据路径存在、pytest collection manifest 中的完整 nodeid 集合（含类名和参数实例）全部实际执行且通过，才标为 `covered`；failure、error、skip/xfail、未定义用例、缺失参数实例或只运行类/文件中一部分测试都会保持 `mapped`。具体 pending 项和总数以当前命令输出为准，不要从旧文档复制固定通过数量。

## 合成信号与功效

统计配置在运行前固定：目标 IC、种子、显著性水平、目标功效和样本量。目标 IC 的恢复要求预注册样本量足够且置信区间同时排除零并包含目标；否则结果为 `INCONCLUSIVE`。零漂移随机对照只要求毛收益接近零、净收益接近负交易成本；真实市场只比较同区间匹配基准的超额，不能要求随机多头原始收益为负。

## 收益归因

`quantide.service.attribution_facts` 从回测、Paper 或模拟柜台的事实快照提取权益、持仓、成交、费用、外部现金流和公司行为，交给独立归因数学计算。报告同时保留：

- 原币金额和每日/链接后贡献；
- 价格、执行、成本、分红、外部流入和显式残差；
- 按账户、策略和资产的贡献；
- 同区间基准比较；
- 数据来源指纹、口径和缺失事实警告。

拆分按事件调整期初股数与价格，保持财富守恒；现金分红进入现金；外部现金流先按事件分段再做时间加权和 Carino 链接。缺少公司行为或估值价格时报告数据不足/残差，不补造事件。网页上的账户“收益归因”和 SHAP 预测解释见[预测解释与收益归因](prediction-explanation.md)。

## 月线与多周期示例

`MonthlyMAStrategy`（`1M` 闭合月线聚合、`MonthlyIntentStore` 跨模式幂等提交）与 `LightGBM1MStrategy` / `LightGBM30mStrategy` 的设计口径及 `local-monthly:`/`local-30m:` 对拍入口见[月线均线策略](monthly-strategy.md)和[多周期机器学习策略](multi-interval-strategies.md)。

## 已知边界

- `INCONCLUSIVE` 不是通过；发布门禁拒绝空执行、skip/xfail 和证据缺失。
- 当前进程审计不是不可信 Python 的安全沙箱。
- 真实券商实盘和行业/风格归因不在 CE 范围内。
- 审计不会自动覆盖任意第三方策略、任意柜台适配器或所有数据源组合。
- 三平台确定性发布门禁只能在 CI 矩阵执行和留证，本地 preflight 不伪造平台结果。
