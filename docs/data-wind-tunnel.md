# 数据风洞

数据风洞把“AI 可以任意实现，只要通过确定性检验”的方法论用到数据接入上：Provider 怎么写不限，但必须通过同一套检验才能注册。

## 三层检验

| 层 | 检查 | 判定 |
| --- | --- | --- |
| **L1 契约** | 列名、dtype、主键唯一、空结果带标准列、`*_status` 取值合法且与空值一致、价格/`adjust` 为正（`down_limit` 除外）、`volume`/`amount ≥ 0`、额外列放行（建议按主键排序，不作为 L1 拒检项） | 违规即 `FAIL` |
| **L2 样本比对** | 只在“样本集 ∩ 声明覆盖范围”内逐行逐字段比较 | 有差异即 `FAIL`；交集不足即 `INCONCLUSIVE` |
| **L3 不变量与跨周期一致性** | `L3.invariants` 检验 `high ≥ max(open, close)`、`low ≤ min(open, close)`、`down_limit ≤ up_limit`、`adjust > 0`；若同时声明 `bars:1d` 与 `bars:30m`，触发 `L3.minute_daily_consistency`（首根 `open`/末根 `close` 绝对差 ≤ 0.005，30m `high`/`low` 包含于日线范围内，`volume`/`amount` 相对差 ≤ 2%，停牌标注一致） | `L3.invariants` 违反即 `FAIL`；`L3.minute_daily_consistency` 为非阻塞 `WARN`（同样在 CLI/Web/AI `enable`、向导完成页与 30m 报告徽章展示） |

## 容差

| 字段 | 容差 |
| --- | --- |
| 价格、涨跌停 | 精确相等（`abs ≤ 1e-9`，不放宽到 0.01 带） |
| 成交量（手） | 精确相等 |
| 成交额（千元） | 相对误差 ≤ 1e-6 |
| 名称、拼音 | 不比较 |
| 复权因子 | 只比较非空与正负，不比较数值 |

价格不放宽到 0.01 元，是因为“被舍入到 1 位小数”正是要检出的缺陷之一。

## 判定

| 状态 | 含义 |
| --- | --- |
| `PASS` | 交集内全部一致，行数与关键 case 覆盖达到下限 |
| `FAIL` | 任一必需检查不一致 |
| `INCONCLUSIVE` | 交集过小、关键 case 未覆盖、权限/限频/超时/预算不足 |
| `STALE` | 源码、声明、样本集版本或样本文件哈希变化，旧结论失效 |
| `UNVERIFIED` | 从未检验 |

预算、子进程（默认 60 秒）超时或进程崩溃统一判 `INCONCLUSIVE`（退出码 `4`）而不是 `FAIL`：那是证据不足或环境限制，不把基础设施失败混同于逻辑错误。

## 覆盖下限与必测 case

行数与交易日下限按数据集分别设定（`calendar` 30 行 / 3 日、`security_list` 20 行 / 0 日、`bars:1d` 与 `bars:30m` 各 200 行 / 3 日、`st_status` / `limit_price` / `adj_factor` 各 60 行 / 3 日、`security_history` 5 行 / 0 日），低频数据集不会因为“行数不够”被永久判成证据不足。

必测 case 按数据集定义，且只在 Provider 声明了对应市场时要求。只做沪深的 Provider 不因缺北交所 `limit_30pct` 被判 `INCONCLUSIVE`。

## 已知限制

外部接口在停牌日可能不返回行（例如 Tushare `daily` 省略停牌日）。风洞在 L2 缺键检查中排除样本里 `price_status == "suspended"` 的键：停牌日缺行不判缺键，若接口确实返回了该日行则仍照常逐字段比对，停牌行带有价格会在 L1 被拒绝。`bars:1d`/`bars:30m` 的必测 case 因此不再包含 `suspended`/`resumed`。

风洞按声明逐市场并携带样本 `assets` 与起止日期范围请求 Provider；`sec_types` 默认 `("stock",)`，只有声明包含 `index` 时才会请求并比对样本中的指数日线。全量同步时 `assets=()` 表示拉取该市场全部证券。

## 诊断

失败时输出 `dataset / asset / date / field / expected / got / case` 与提示：

```json
{
  "dataset": "bars:1d",
  "asset": "600519.SH",
  "date": "2024-05-15",
  "field": "volume",
  "expected": 17350.67,
  "got": 1735067.0,
  "case": "normal",
  "hint": "成交量疑似单位不是手（股→手应除以 100）"
}
```

## 验收样本集

样本集是**代码正确性夹具**，不是行情分发：少量品种、离散时间点、明文 parquet，单文件 ≤ 500 KB。

- 近期层：除权除息、ST 戴帽/摘帽、涨跌停（如 `limit_20pct` / `limit_30pct`，10% 主板样本记在 `normal` 层）、新股首日、指数日线（`index_bar`，仅在声明 `sec_types` 含 `index` 时纳入）、长假边界、30 分钟午休边界、上市/退市/退市整理期。
- 历史层：2016 熔断提前收盘、2020-08-24 创业板改制、已退市证券、改名证券。
- 每行带 `case` 与 `layer` 标签；`manifest.json` 记录版本、逐文件 sha256、行数与区间。

```bash
millionaire sample install --json
```

样本集版本与逐文件哈希都进入 Provider 指纹：改内容（即使版本号不变）也会让旧 `PASS` 变 `STALE`。

## 防硬编码

- 风洞在隔离子进程运行，Provider 进程的环境与工作目录不含样本路径。
- L3 当前基于 Provider 返回的样本窗数据校验 `L3.invariants` 与 `L3.minute_daily_consistency`（样本外固定种子抽样规划于后续版本扩展）。
- AST 静态扫描严格限制 `quantide.*` 导入白名单（`ports` / `schema` / `errors`），拒绝样本路径字面量、超过 50 项的单个字面量集合、相对导入、包属性访问及 `importlib`/`builtins`/`_imp`/`runpy`/`sys.modules`/动态执行绕过（`CHECKER_VERSION = "1.1.0+scan-1.2.0"`），详见[数据集与 Provider](data-providers.md)。

## 相关

- [数据集与 Provider](data-providers.md)
- [标准行情交换协议](SQEP.md)
- [因子风洞机制](wind-tunnel.md)
- [AI 辅助开发](ai-development.md)
