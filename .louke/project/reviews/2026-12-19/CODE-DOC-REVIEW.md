# 代码与文档审查（2026-12-19）

## 范围

本次以最近提交 `0207a1ce`、`571e08be`、`8da9c3fa` 为重点，核对初始化向导、30 分钟同步、Dataset Provider、数据风洞和 Web 任务按钮的实现与用户文档。

## 已更新的文档事实

- `example_pool` 下载成功后会自动链式启动 `all_shsz` 全沪深 30 分钟线后台补齐；向导完成不代表该后台任务已结束。
- Provider `sync` 已支持 `bars:1d` 写入 `data/bars/daily`，并保留既有日线辅助字段；`bars:30m`、`calendar`、`security_list` 仍不可写。
- Provider 当前指纹为 `ACCEPTED` 时可以启用和同步；它代表管理员明确接受符合规则的轻微成交量/成交额跨源取整差异。
- Provider 样本对照已经由独立产出子进程和比对子进程执行，路线图不再把它列为待实现能力。

## 需要修复的代码问题

1. `quantide/service/provider_sync.py` 的 `sync_provider(..., assets=...)` 将资产列表传入 Provider 请求，却没有对 Provider 返回的 DataFrame 再做资产白名单过滤。Provider 忽略请求中的 `assets` 时，可能把同一市场、日期范围内的其它证券也写入本地存储。应在写入前按标准化证券代码执行 fail-closed 过滤，并为该情形补充回归测试。
2. `quantide/web/pages/system/jobs.py` 的“立即同步”及禁用“同步中”按钮使用 `q-settings-action`，没有遵守 `docs/ui.md` 和 `AGENTS.md` 规定的 `q-btn q-btn--sm q-btn--ghost` 次要表格操作样式。当前测试验证了禁用状态和防重复提交，没有验证该样式合同。
3. `example_pool` 的实现会在示例任务成功后自动启动全沪深任务，但向导选项名称和原有用户预期仍是“仅示例标的”。本次已将文档改为描述实际行为；产品上仍应决定是保留该隐式升级，还是让用户明确选择全市场下载，并同步调整代码和界面文案。

## 验证

- `.venv/bin/python -m pytest -q tests/unit/quantide/service/test_provider_service.py tests/unit/quantide/data/datasets/test_provider_sync.py tests/unit/quantide/data/datasets/test_wind_tunnel.py tests/unit/quantide/web/pages/system/test_jobs_ui_refresh.py`：67 passed。
- `.venv/bin/python -m pytest -q tests/unit/quantide/web/test_init_wizard.py tests/unit/quantide/data/datasets/test_provider_two_process.py tests/unit/quantide/service/test_ai_provider_tools.py tests/unit/quantide/web/test_ai_pages.py tests/unit/quantide/web/test_provider_panel.py`：150 passed，1 个第三方 Starlette 弃用警告。
- 系统 Python 直接运行 pytest 失败，因为系统环境没有安装 pytest；后续改用仓库 `.venv` 完成测试。
