# AC-5118：v0.6 冻结基线与测试后继升级

首次发布阶段通过。主审从 `tests/assets/upgrade/v06_v1_baseline` 的副本验证真实事务升级、登录（正确与错误口令）、账户事实、模型引用、外部因子发现、关键报告。生产 registry 只有 v1，现行程序拒绝测试升级后的 v2 数据库。第二个正式版本起才有正式“上一发布版 → 当前”输入。

独立重建所得 10 个文件与冻结物逐文件逐字节一致。冻结数据库已从通用 `quantide.db` 忽略规则中单独放行，供后续授权暂存。定向测试 112 项通过，仓库布局检查通过。证据：`/private/tmp/millionaire/86bf9d000c05/ac5118-frozen-independent.75vykW/`。

AC-5109 本轮不新增计数：在兄弟测试迁移的 apply 和 verify 之间分别删除 `acc-2`、将 `filled` 映射为 0、写入文本类型的 `status_code`；三次均错误提交为 v2。参见上述目录 `mutations.json`。需证明同一 verify 对损坏实际拒绝且回滚到 v1。

**后续复验：AC-5109 通过。** 用修复后的同一 verify 运行真实迁移事务：分别删行、写错状态映射、写入文本状态码、覆盖改名字段的原值，四次均在 verify 阶段拒绝，数据库文件恢复到与 v1 副本逐字节一致。无故障对照成功到 v2，三个金额与手算的 105000、176000、75000 分一致。冻结基线和迁移内核 48 项通过（含 NULL、金额与新旧列不一致反例）。仓外证据：`/private/tmp/millionaire/86bf9d000c05/ac5109-transaction-reaccept.FQ5IaL/independent.json` 及同目录 `tests.xml`。
