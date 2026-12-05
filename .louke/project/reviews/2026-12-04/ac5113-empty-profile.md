# AC-5113：空环境恢复的独立业务核对

**AC-5113 已通过（默认备份范围，恢复到全新目标）。** 下述第一轮核对内部恢复内核，第二轮另以用户 CLI 独立复验。停服回滚归其他条款。

2026-12-04 主审使用仓外临时 v1 同目录 profile，实际运行 `python -m quantide.cli backup --output … --json`。将来源、外部因子和策略三个目录全部移开后，调用现有 `restore_candidate_bundle` 重建全新根，并在另一个进程对重建的配置目录执行 `doctor --json`。结果：`VERIFIED` → 演练恢复 → `CURRENT`。

- 逐列对照预先写定的账户 `review-acct`、订单 `o1`、成交 `t1`、持仓和资产行；成交 50 股、价格 11.25、费用 1.50，可用持仓 40 股、现金 440.75、总资产 1003.25。
- 从恢复后的 SQLite 工作区配置读取外部因子与策略文件并核对内容。比对关键报告的账户、总资产和模型引用；用恢复目录中的真实 `ModelStore.load_ref` 打开该引用并核对工件元数据和模型内容。只加载测试自身生成的模型。
- 复验结束时三个原路径仍不存在。仓外证据：`/private/tmp/millionaire/86bf9d000c05/ac5113-business-review.MOztXL/`（`backup-result.txt`、`doctor-result.txt`、`business-oracle.json`）。

**用户 CLI 整条复验**：对第一轮真实 `backup` 生成且三处原路径仍不可用的包，启动 `python -m quantide.cli restore --bundle … --target … --json` 独立子进程，得到 `0/RESTORED`；在返回的配置根上另起 `doctor`，得到 `0/CURRENT`。按第一轮的手写预期重新查询五张表、按 DB 设置读取两个外部工作区、比对原关键报告、通过模型仓库载入同一版本工件。对已存在的恢复根再次执行返回 2，树内文件内容未改；对修改因子字节的包执行返回 4，未创建目标。原包各文件哈希未变。CLI 单测和子进程 e2e 共 16 项通过。证据：`/private/tmp/millionaire/86bf9d000c05/ac5113-cli-independent.DHE5rJ/`（`oracle.json`、各次 CLI JSON、`tests.xml`）。
