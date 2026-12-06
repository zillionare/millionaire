# AC-5115 独立验收：迁移结果与实际落盘状态

2026-12-04：通过。`doctor`、`migrate check/apply` 与 `backup` 定向复验共 89 项。真实 CLI 对当前 v1 不写入；测试侧使用冻结基线与仅供测试的后继 registry，通过生产 apply handler 进行事务验收。

| 独立场景 | 返回结果及落盘事实 |
| --- | --- |
| 合格备份，v2 校验通过 | 0 / MIGRATED，数据库为 v2，已执行列表含 v2，无待执行步骤 |
| v2 已提交，v3 校验失败 | 5 / FAILED，实际与报告均为 v2，报告源已修改，仅 v3 待执行 |
| 备份后源新增业务索引 | 4 / BACKUP_SCHEMA_MISMATCH（诊断码），仍为 v1 |
| 仅修改历史 applied_at 或 app_version | 两种均为 4 / BACKUP_SOURCE_MISMATCH（诊断码），仍为 v1 |

后三种不匹配输入的临时源目录在拒绝前后逐文件内容相同。证据：`/private/tmp/millionaire/86bf9d000c05/ac5115-final-reaccept.SwneZ9/oracle.json`、同目录 `tests.xml`。安装器失败处理另按 AC-5114/5117 验收。
