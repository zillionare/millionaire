# CE 内建策略认证材料

| 内容 | 唯一来源（相对仓库根目录） |
|---|---|
| 七策略共用的 RC1 行情、日历及辅助表 | `tests/assets/strategy_certification/ce-strategy-input-v1-rc1.zip`、`SHA256SUMS`、`build-rc1.py.txt` |
| LightGBM1D 正式日频预期 | `tests/assets/strategy_certification/lightgbm_1d/`：`manifest.json` 锁定输入、环境和六份预期；`decisions.csv`、`training.csv`、`orders_fills.csv`、`framework_liquidation.csv`、`daily_ledger.csv`、`summary.json` |
| LightGBM1D 独立计算、真实回测及比较 | `tests/certification/`（入口 `check_daily.py`，参考计算不导入 `quantide`） |
| 双均线公开预期（回测、仿真、实盘对照片段） | `tests/assets/baselines/dual_ma_2024.*.json` |
| 历史复核记录，不是回归输入 | `.louke/project/reviews/2026-12-09/`、`.louke/project/reviews/2026-12-10/`。其余策略不能因为有报告就视为具备与日频相同的、自包含的预期和运行程序。 |

## 按需运行 LightGBM1D 回归

在项目 Python 3.13 环境中安装项目和 `ml30m` extra。从仓库根目录运行：

```sh
python -B -m scripts.artifact_paths --run python -I -B tests/certification/check_daily.py
```

默认先验证行情和预期哈希，独立重建六份预期并核对 SHA-256，再用生产策略回放同一份 `controlled` 行情，对齐 241 日全截面排名、49 次重训的窗口与样本数、229 笔策略成交、4 笔框架清仓、每日账本、期末权益和五项绩效指标。单独重建使用 `--mode oracle`，仅比较真实回测使用 `--mode replay`。逐字节复算使用 `lightgbm_1d/manifest.json` 所列数值库版本。输入和正式预期只读，新产物写到控制台打印的外部目录；失败返回非零。不要从生产回测导出结果覆盖预期。

**发布判断只看这里的 `rc1-daily-v2`**。错误的旧日频预期不作为 fixture 保存，也没有可选入口。完整认证按需运行，不接入日常 pytest 或 CI。此认证针对固定的 CE 合成场景，并不等于所有策略、行情或平台已通过发布门禁。

## 行情输入：v1 RC1

`ce-strategy-input-v1-rc1.zip` 是普通 Git 二进制文件，不需要 Git LFS。大小 2,602,920 字节，固定输入的 SHA-256 见 `SHA256SUMS`。本地使用 `unzip -p ce-strategy-input-v1-rc1.zip manifest.json` 可查看上游输入来源、工具版本、各表行数及哈希。维护者确认该快照可以分发；归档内原始清单保留候选阶段的说明，以免改变已经验证过的字节。

- `observed/` 是历史夹具；复现双均线黄金账本时，只开放 2024 年的日线（不能附加 2023 年的预热）。
- `controlled/` 是确定性合成行情。分钟、日线可对齐，用于验证交易信号、成交和日终损益，不是投资业绩样本。
- 仅将选中的 profile 解包到**源码树之外**的临时数据目录；不要在此目录内解包或写运行数据。新增的完整七策略认证按需运行，不由日常单测或 CI 自动触发。

从本目录运行 `shasum -a 256 -c SHA256SUMS` 校验整包。`build-rc1.py.txt` 是生成该版本的原始 Python 配方，作为固定证据逐字节保存，哈希与包内 `manifest.json` 的 `builder.sha256` 一致。若要复现，在仓库根目录、使用清单所列 numpy/pandas/pyarrow 版本运行：

```sh
out=$(mktemp -d)
python -I -B tests/assets/strategy_certification/build-rc1.py.txt "$PWD" "$out"
```

验收结论及边界见 `.louke/project/reviews/2026-12-09/RC1-STRATEGY-CERTIFICATION.md`。数据变更应另起版本并重新验收，不覆盖该归档或以生产回测输出替代独立预期。
