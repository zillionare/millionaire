# CE 内建策略认证输入：v1 RC1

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
