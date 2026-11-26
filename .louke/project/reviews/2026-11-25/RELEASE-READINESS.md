# v0.5 发布就绪核对（2026-11-25）

范围：v0.5-001（AC-5001～5028）、v0.5-002（AC-5201～5228）、v0.5-003（AC-5301～5327）。
判定口径：**已覆盖** = 有绑定到具体测试节点的证据且节点通过；**部分覆盖** = 有测试但只覆盖验收文字的一部分；**缺失** = 没有对应证据；**待维护者** = 与已定稿契约冲突，需维护者裁决。

## 1. 接管时状态

| 项 | 结论 |
| --- | --- |
| 分支 / HEAD | `codex/v05-003-multi-interval` / `bb998a1` |
| 工作区 | **不干净**：76 个已跟踪文件被修改、29 个未跟踪文件（+6609/−807） |
| opencode 产出位置 | **全部在工作区，无任何提交**（8 份 round 记录均写明 "No commit … was performed"） |
| 第二个 worktree | `/private/tmp/millionaire/86bf9d000c05/fix-wizard-realtime-next`（`538666c`），干净，未触碰 |
| stash | 空 |
| opencode 是否仍在写 | 否。最后改动 21:39；23:10–23:11 会话因 `no available account` 连续失败后停止；近 15 分钟无文件改动、无测试进程 |
| 基线门禁 | `check_quality` 四项 PASS；`mypy quantide` 479 文件无错；`--check-layout` / `git diff --check` 通过 |
| 基线全量单测 | `tests/unit` + `tests/ground_truth` + `tests/quality` **6380 passed, 3 skipped**（收尾态 **6403 passed, 3 skipped**） |

**与交接说明的差异**：交接说"产出体现在 git 提交里"，实际没有任何 11-25 的提交。本文件与 PROGRESS 以仓库实际状态为准。

## 2. 已修复的交接遗留项

| 项 | 结论 |
| --- | --- |
| `538666c`（向导实时行情步骤静默失败） | 未进入 `codex/v05-003-multi-interval`；对 HEAD 做 3-way apply 无冲突，待 cherry-pick |
| `893bd94` 回归（`test_init_wizard_download_uses_fixture_backed_tushare_data` 的 `assert minute_frame.is_empty()`） | **已在工作区修复**：用例显式传 `minute30_mode="none"`，断言核心初始化后分钟库为空。该文件 2 passed |
| 4 个既有 e2e 失败 | `test_dual_ma.py` 2 项：**已修复**（用例显式 `slippage: 0.0`；默认 0.001 滑点由新用例独立钉住），3 passed。`test_ai_studio_closed_loop.py` 2 项：**已修复**（round 5 的耗时收口），5 passed |
| 新增 `noqa`（违反硬约束） | `provider_runner.py` 两处 `# noqa: BLE001` **已移除**，改由 `process_runner` 把逃逸异常转成结构化失败 |

## 3. AC 核对表（v0.5-001，AC-5001～5028）

机器矩阵 `quantide/audit/acceptance.py` + `acceptance_v05.py` 已为 AC-50xx 逐项绑定节点，`scripts/run_v05_acceptance.py` 可执行校验。本表按同一绑定复核。

| AC | 绑定测试（代表节点） | 判定 |
| --- | --- | --- |
| AC-5001 | `factors/test_plugins.py::test_discovers_valid_plugin_and_source_hash`、`::test_registry_merges_plugin_into_feature_panel`、`::test_default_backtest_params_follow_strategy_interval` | 已覆盖 |
| AC-5002 | `test_plugins.py::test_bad_files_are_isolated_with_structured_reasons`、`::test_discovery_isolates_system_exit`、`::test_discovery_enforces_import_timeout`、`::test_source_checkout_directory_is_rejected` + `test_factor_study_tasks.py` 8 项 | 已覆盖 |
| AC-5003 | `test_plugins.py::test_source_change_invalidates_cache_and_hash`、`test_factor_audit_badge.py::test_unverified_then_pass_then_stale_on_source_change`、`::test_data_signature_tracks_minute_and_pit_dependency_revisions` | 已覆盖 |
| AC-5004 | `audit/test_plugin_audit.py` 契约/未来扰动/冷热缓存节点 | 已覆盖 |
| AC-5005 | `test_plugin_audit.py` 四类坏因子 + `first_difference` 节点 | 已覆盖 |
| AC-5006 | `test_factor_research.py` 正交性节点（`max_abs_rank_corr`、`HIGH_COLLINEARITY`） | 已覆盖 |
| AC-5007 | `test_v05_factor_presets.py::test_validate_preset_rejects_strategy_interval_mismatch` 等 | 已覆盖 |
| AC-5008 | `test_v05_factor_presets.py::test_ablation_locks_all_shared_conditions`、`::test_ablation_variant_shap_keeps_only_changed_features` | 已覆盖 |
| AC-5009 / AC-5010 | — | 已撤销（维护者 2026-11-23，`DEMO-BUNDLE-WITHDRAWAL.md`） |
| AC-5011 | CLI `--json` 信封与退出码节点（`test_cli.py`、`test_research_cli.py`） | 已覆盖 |
| AC-5012 | `tests/e2e/test_v05_research_cli_skill.py`（真实子进程闭环） | 已覆盖 |
| AC-5013 | `test_factor_audit_badge.py` bound/legacy/frozen/reaudit 节点 | 已覆盖 |
| AC-5014 | `mkdocs build --strict`、README/docs 一致性 | 已覆盖（文档门禁） |
| AC-5015 | BaoStock 日线适配器 + 市值缺失降级节点 | 已覆盖 |
| AC-5016 | `test_tracking_universe_contract.py`、`test_v05_pit_and_labels.py` | 已覆盖 |
| AC-5017 | `test_lightgbm_1d.py::test_training_target_frozen_three_label_oracle` | 已覆盖 |
| AC-5018 | `test_v05_risk_extension*.py` | 已覆盖 |
| AC-5019 | `test_shadow_intraday.py`、`tests/e2e/test_v05_30m_ledger.py` | 已覆盖 |
| AC-5020 | `test_shadow_intraday.py` 缺口/重启/跨段节点 | 已覆盖 |
| AC-5021 | `docs/native-installation.md` 等文档门禁 | 已覆盖（文档门禁） |
| AC-5022 | CE 边界节点（`test_ce_parity.py`、pro 模块缺席断言） | 已覆盖 |
| AC-5023 | 范围红线（无新增靶场 CLI/告警 UI） | 已覆盖 |
| AC-5024 | 全量离线 + 变异 + 覆盖率门禁 | 已覆盖 |
| AC-5025 | `test_directories_settings.py` 路径探针 | 已覆盖 |
| AC-5026 | `test_network_settings.py`、`test_v05_ai_agent.py` 脱敏节点 | 已覆盖 |
| AC-5027 | `tests/e2e/web/test_ai_studio_closed_loop.py`（5 passed） | 已覆盖 |
| AC-5028 | `test_ai_studio_closed_loop.py::test_web_studio_cancel_stops_background_round`、`test_v05_ai_agent.py` 取消/代际节点 | 已覆盖 |

## 4. AC 核对表（v0.5-002，AC-5201～5228）

| AC | 绑定测试（代表节点） | 判定 |
| --- | --- | --- |
| AC-5201 | `test_ports.py::test_undeclared_dataset_is_not_supported`、`::test_undeclared_market_is_not_supported`、`::test_none_result_becomes_typed_empty_frame` | 已覆盖 |
| AC-5202 | `test_wind_tunnel.py::test_missing_core_datasets_reports_gaps`、`test_registry.py::test_different_markets_are_independent` | 已覆盖 |
| AC-5203 | `ground_truth/datasets/test_schema_oracles.py::test_missing_semantics_verdict`、`test_builtin.py::test_tushare_limit_missing_value_is_null_not_zero`、`::test_tushare_adjust_missing_value_is_null_not_one`、`test_store.py::test_merge_daily_*` | 已覆盖 |
| AC-5204 | `test_wind_tunnel.py::test_volume_in_shares_is_fail`、`::test_price_rounding_is_fail_with_hint`、`test_compare.py::test_amount_hint_mentions_kilo_yuan_when_reported_in_ten_thousands`、`test_validation.py::test_extra_columns_are_allowed` | 已覆盖（成交量按股、价格舍入、成交额单位各有一条带提示的 FAIL 断言） |
| AC-5205 | `test_schema_oracles.py::test_securities_on_matches_hand_calculated_interval` | **部分覆盖**：oracle 是测试内参考实现，生产侧无 `securities_on` 独立入口 |
| AC-5206 | `test_schema_oracles.py::test_minute_slots_match_eight_closed_bars`、`::test_market_code_mapping_is_bijective`、`test_builtin.py::test_baostock_slots_skip_lunch_break` | 已覆盖（提前收盘 `close_time` 仅有 Tushare 空值断言） |
| AC-5207 | `test_provider_cli.py::test_discovery_skips_broken_files`、`::test_source_checkout_provider_dir_is_rejected`、`::test_discovery_reports_an_invalid_provider_id`、`::test_discovery_reports_a_duplicate_provider_id` | 已覆盖（`DuplicateProviderId` 本身是死分支，见 B6；实质要求“同一 id 不产生两个 Provider”已由 `FilenameMismatch` 用例覆盖） |
| AC-5208 | `test_provider_cli.py::test_register_refuses_non_pass`、`test_provider_currentness.py`（同版本改摘要/改校验器/声明变化/旧格式/完整性/超时） | 已覆盖 |
| AC-5209 | `test_registry.py::test_enable_key_is_single_market`、`::test_replacing_a_provider_writes_history`、`::test_different_markets_are_independent` | 已覆盖 |
| AC-5210 | `test_wind_tunnel.py::test_insufficient_coverage_is_inconclusive`、`::test_missing_required_case_is_inconclusive`、`::test_calendar_uses_its_own_lower_floor` | 已覆盖 |
| AC-5211 | `test_wind_tunnel.py::test_price_rounding_is_fail_with_hint`、`::test_volume_in_shares_is_fail`、`::test_missing_limit_filled_with_zero_is_fail_on_l1`、`::test_backfilling_history_with_the_current_st_snapshot_is_fail` | 已覆盖（四类坏 Provider 各有一条端到端 `FAIL` + 首个差异断言） |
| AC-5212 | `test_compare.py::test_adjust_is_compared_by_sign_only` | 已覆盖 |
| AC-5213 | `test_static_scan.py`（9 项）、`test_provider_cli.py::test_check_rejects_a_provider_that_reads_the_sample_path`、`::test_cli_check_accepts_a_provider_file_path_without_parent_import`、`tests/e2e/web/test_provider_web_isolation.py` | 已覆盖 |
| AC-5214 | `test_samples.py::test_install_is_idempotent`、`::test_failed_install_leaves_no_staging`、`::test_tampered_file_fails_verification` | 已覆盖 |
| AC-5215 | `test_samples.py::test_recent_cases_cover_the_required_set`、`::test_history_cases_cover_the_required_set`、`::test_every_file_is_within_the_size_budget`、`test_sample_case_coverage.py` | 已覆盖（北交所部分为 v0.5 已知限制，见 D-37） |
| AC-5216 | `test_provider_cli.py::test_json_output_has_no_nan`、`::test_enable_rejects_interval_mismatch`、`::test_provider_enable_unknown_is_rejected`、`test_error_codes.py` | 已覆盖（`not_supported`→2 / `schema_mismatch`→3 的 CLI 入口已由 `test_child_errors_are_rebuilt_as_their_classified_types` + 退出码用例覆盖） |
| AC-5217 | `test_ai_provider_tools.py`（17 项）、`test_ai_workbench.py`（10 项）、`tests/e2e/test_v05_provider_workshop.py::test_web_provider_studio_closed_loop_with_mock_model` | 已覆盖 |
| AC-5218 | `test_minute30_plan.py`（8 项）、`test_minute30_wizard.py`（7 项）、`test_init_wizard.py::test_run_data_sync_downloads_the_example_pool_after_core_init`、`tests/e2e/web/test_init_wizard_tushare.py::test_init_wizard_default_example_pool_downloads_only_30_assets_in_separate_task` | **部分覆盖**：`all_shsz` 有后台任务与北交所提示的单元断言，但没有“后台任务页展示剩余预算/进度”的独立 UI 断言 |
| AC-5219 | `tests/e2e/test_v05_provider_workshop.py::test_skill_closed_loop_init_check_fix_register_sync` | 已覆盖 |
| AC-5220 | `test_store.py::test_write_aux_*` / `::test_merge_daily_*`（7 项）、`test_builtin.py::test_baostock_declares_only_30m_and_no_limit` | 已覆盖 |
| AC-5221 | `test_readiness.py`（19 项）、`test_run_readiness.py`（13 项）、`test_research_cli.py` 的 `INSUFFICIENT_DATA` 信封、`test_strategy.py` 的 Web 拦截、`tests/e2e/web/test_{daily,30m,monthly}_gate_recheck_journey.py` | 已覆盖 |
| AC-5222 | `test_provider_panel.py`、`tests/e2e/web/test_provider_web_isolation.py`（5 项：子进程发现、同版本改摘要 STALE、Web/CLI 共享注册表、隔离检查不导入父进程、发现失败诊断） | 已覆盖 |
| AC-5223 | 全量离线 + 门禁 | 已覆盖 |
| AC-5225 | `test_builtin.py::test_builtin_tushare_bars_passes_the_full_wind_tunnel`（SH/SZ/SH+SZ/SH+SZ+BJ 四参数，真实 `tushare_read` 路径，L1/L2/L3 全 PASS）、`::test_baostock_declares_only_30m_and_no_limit`、`test_sample_case_coverage.py::test_a_beijing_only_provider_stays_inconclusive_on_the_two_suspension_cases` | **已覆盖（沪深）**；**BJ-only 为 v0.5 已知限制**（D-37），AC 文字已加注 |
| AC-5226 | `test_error_codes.py`（7 项）、`test_provider_cli.py::test_child_errors_are_rebuilt_as_their_classified_types` | 已覆盖 |
| AC-5227 | `test_provider_cli.py`（45 项：list/sync 子进程、timeout/memory/cancelled/failed 各自诊断、`not_enabled`、未注册拒绝、`--market` 过滤）、`test_provider_sync.py::test_calendar_window_filters_returned_rows_without_changing_the_snapshot` | 已覆盖 |
| AC-5228 | `mkdocs build --strict`、`mkdocs.yml` 收录 | 已覆盖（文档门禁） |

## 5. AC 核对表（v0.5-003，AC-5301～5327）

| AC | 绑定测试（代表节点） | 判定 |
| --- | --- | --- |
| AC-5301 | `test_strategy_cli.py::test_template_names_cover_the_six_templates`、`test_strategy_cli.py::test_every_template_renders_valid_python`、改名 grep（`quantide/`、`skills/` 零命中） | 已覆盖（`STRATEGY_ID` 取类名，AC 文字已按 D-38 修订） |
| AC-5302 | `test_strategy_cli.py::test_list_reports_every_strategy_as_unverified`（三个类名）、`::test_list_reports_the_interval_of_each_lightgbm_strategy`（逐项 `1d`/`30m`/`1M`） | 已覆盖（`STRATEGY_ID` 取类名，AC 文字已按 D-38 修订） |
| AC-5303 | `test_lightgbm_30m.py::test_decides_once_per_closed_slot_and_never_on_a_forming_bar` | 已覆盖 |
| AC-5304 | `test_lightgbm_30m.py::test_top_k_limits_the_target_set` | 已覆盖 |
| AC-5305 | `ground_truth/datasets/test_intraday_labels.py`（12 项）、`test_lightgbm_30m.py::test_labels_come_from_the_t_plus_one_contract` | 已覆盖 |
| AC-5306 | `test_intraday_labels.py::test_label_is_null_when_exit_bar_open_is_missing`、`MUT-5307` | 已覆盖 |
| AC-5307 | `ground_truth/datasets/test_schema_oracles.py::test_minute_slots_match_eight_closed_bars`、`test_builtin.py` 30m 映射 | **部分覆盖**：数据风洞 L3 的“30 分钟聚合与日线一致”未实现（`wind_tunnel._invariant_failures` 无该检查），规格写明初期为警告级 |
| AC-5308 | `test_intraday_labels.py::test_availability_*`、`test_strategy_engine.py::test_replay_accepts_a_next_day_sell` | 已覆盖 |
| AC-5309 | `test_strategy_engine_tunnel.py::test_overselling_at_fill_time_fails_the_account_check`、`MUT-5302` | 已覆盖 |
| AC-5310 | `test_backtest_broker.py::test_buy_minute_rejects_when_fully_locked_at_up_limit`、`::test_sell_minute_rejects_when_fully_locked_at_down_limit`、`::test_sell_minute_fills_at_down_limit_when_not_fully_locked`、`test_strategy_engine.py::test_reduce_orders_keeps_unfilled_intents` | 已覆盖（限价缺失时 `backtest_orders` 抛 `NoDataForMatch` 并写 `status_msg`，下一根重新决策） |
| AC-5311 | `test_strategy_engine.py::test_perturbation_only_touches_bars_after_the_cutoff`、`test_minute_factors.py::test_alignment_never_leaks_the_same_day_value` | 已覆盖 |
| AC-5312 | `test_intraday_labels.py::test_purge_keeps_only_matured_exits`、`::test_purge_compares_an_aware_decision_time_on_the_exchange_clock` | 已覆盖 |
| AC-5313 | `test_lightgbm_1d.py::test_required_datasets_match_the_columns_the_strategy_reads`、`test_readiness.py::test_require_strategy_ready_*`（4 项） | 已覆盖 |
| AC-5314 | `test_lightgbm_1m.py`（8 项）、`ground_truth/datasets/test_monthly_rank.py`（16 项） | 已覆盖 |
| AC-5315 | `test_minute_factors.py::test_daily_factors_align_from_the_next_session_only`、`test_strategy_gate.py::test_feature_intervals_records_each_factors_source_interval`、`::test_feature_intervals_is_empty_for_no_factors` | **待维护者**：来源周期映射与日线→30m 的内建对齐已实现并有测试；但注册表**拒绝** 1d→30m（`resolve_feature_selection` 抛错，`test_interval_filtering_rejects_cross_period_factor` 正钉住该拒绝），与 AC 要求相反，见 B2 |
| AC-5316 | `test_strategy_wind_tunnel.py::test_zero_trade_smoke_is_inconclusive`、`test_strategy_engine_tunnel.py::test_every_builtin_ml_strategy_passes_the_real_tunnel` | 已覆盖 |
| AC-5317 | `test_strategy_wind_tunnel.py::test_badge_is_stale_when_fingerprint_moves`、`test_strategy_gate.py::test_editing_one_bar_turns_the_pass_stale` | 已覆盖 |
| AC-5318 | `test_strategy_wind_tunnel.py::test_simulation_gate_blocks_every_non_pass`（4 参数）、`test_strategy_gate.py::test_deploy_to_paper_is_blocked_without_a_current_pass`、`MUT-5306`、`tests/e2e/web/test_{daily,30m,monthly}_gate_recheck_journey.py` | 已覆盖 |
| AC-5319 | `test_ai_strategy_tools.py`（12 项）、`test_ai_workbench.py::test_strategy_session_uses_the_strategy_tool_set`、`tests/e2e/test_v05_provider_workshop.py::test_web_strategy_studio_closed_loop_with_mock_model` | 已覆盖 |
| AC-5320 | `test_strategy_cli.py::test_check_output_is_strict_json`、`skills/millionaire-strategy-authoring/SKILL.md` | 已覆盖 |
| AC-5321 | 全量离线 + 门禁 | 已覆盖 |
| AC-5322 | `test_strategy_timing_budget.py::test_single_slot_p95_is_inside_the_budget` | 已覆盖 |
| AC-5323 | `ground_truth/datasets/test_minute_factors.py`（9 项） | **待维护者**：五个 30m 因子的 ID/公式/预热/分组/无未来 bar 均有金标准断言，但它们是纯函数、未注册成 `FactorPlugin`，风洞 30m 路径不可达，见 B7 |
| AC-5324 | `test_lightgbm_30m.py::test_contract_declares_30m_and_the_full_dataset_set`、`test_lightgbm_1m.py::test_required_datasets_are_declared` | 已覆盖（日线每 20 交易日 / 750 日的默认值无独立断言） |
| AC-5325 | — | **缺失**：无跨周期因子子集消融；预设不记录因子来源周期（`FactorPreset` 无 `feature_intervals`）；30m/1M 策略不接受预设因子 |
| AC-5326 | `test_strategy_parity.py::test_each_ml_strategy_has_shadow_run_evidence`、`test_shadow_30m_ml.py::test_restart_continues_without_re_filling_or_skipping` | 已覆盖 |
| AC-5327 | `test_strategy_parity.py::test_the_three_ml_strategies_fill_identically_in_backtest_and_paper` | 已覆盖 |

## 6. 发布阻塞清单

### 6.1 已决定（不再是阻塞）

| 项 | 决定 |
| --- | --- |
| 北交所 `bars:1d` 缺 `suspended`/`resumed`（AC-5225 在 BJ-only 上不成立） | **已决定：v0.5 已知限制，v0.6 处理（D-37）**。已补钉住测试、AC 加注、文档“已知限制”小节 |
| AC-5301/5302 的 `STRATEGY_ID` 命名 | **已决定：保留类名（D-38，沿用 D-23），修订 AC/spec/interfaces 文字**。模板名与文件名维持 snake_case |

### 6.2 仍待维护者

| # | 项 | 证据 | 可选方案 | 推荐 |
| --- | --- | --- | --- | --- |
| B1 | **AC-5325 跨周期因子消融缺失** | `FactorPreset` 无来源周期字段；30m/1M 的 `feature_ids` 硬编码为 `feature_columns()`；`SUPPORTS_FEATURE_SELECTION` 只有 `LightGBM1DStrategy` 为真 | (a) 实现 30m/1M 的预设驱动因子 + `feature_intervals` 入预设与指纹；(b) 把 AC-5325 降级为 v0.6 并加注 | (b)：这推翻 story §3.2.7“预设驱动”，属契约变更，需维护者裁决 |
| B2 | **AC-5315 与实现直接矛盾：注册表拒绝 1d→30m，而 AC 要求允许** | 实测 `resolve_feature_selection(["ma20_slope"], "30m")` 抛 `ValueError: 因子周期与策略周期 30m 不匹配`（`factors/registry.py:166`）；`test_plugins.py::test_interval_filtering_rejects_cross_period_factor` 正是钉住这个拒绝行为的现有测试。30m/1M 策略的因子集硬编码为 `feature_columns()`，根本不读预设 | (a) 改注册表允许“粗→细”并向 30m/1M 策略接入预设因子；(b) 把 AC-5315 改写为“当前仅支持同周期，跨周期因子由策略内部固定使用”并记为 v0.6 | (b)：AC 原文与 FR-5310 的表格都写“允许 30m 引用 1d”，实现相反；改实现会推翻 story §6 且与现有测试冲突，属契约变更。<br>**已自主补齐**：`feature_intervals()` 的来源周期映射现有单测（`test_feature_intervals_*`），这部分证据不缺 |
| B3 | **AC-5307 30m 聚合与日线一致的 L3 检查未实现，且样本集本身不一致** | `wind_tunnel._invariant_failures` 无该分支。直接核对样本集：`bars:30m` 与 `bars:1d` 有 37 个可比交易日，其中 **16 天的 high/low 不一致**（如 600519.SH 2024-01-02 日线 high 1718.19、30m 聚合 1716.0），**29 天成交量不一致**（比值 0.99–1.01，疑似单位或截断口径不同）；000040.SZ 2024-07-10 的 30m 全为 null（`suspended`）而同日日线是正常价格行 | (a) 先修样本集让二者逐位一致，再把该检查实现为警告级；(b) 只实现检查、把样本不一致记为已知失败；(c) 明确记为 v0.6 | (a)：AC-5307 原文要求“在样本上通过”，样本不一致时实现检查只会得到 FAIL；(b) 会让风洞报告出现 FAIL，需先确认可接受。**注意：改样本会推翻 D-36“v2 原地升级、v0.6 前不再动”的约定，需维护者裁决** |
| B4 | **52xx/53xx 没有机器 AC 矩阵** | `quantide/audit/acceptance.py` 只收 AC-40xx/50xx；`run_v05_acceptance.py` 的 scope 为 `AC-50` | (a) 扩展现有矩阵（需改 `tests/quality/test_acceptance_baseline.py` 的前缀假设）；(b) 保持人工核对表 | (a)：否则“发布就绪”永远靠人工判断 |

### 6.3 我方可修的部分覆盖（不涉及契约变更）

- AC-5204 成交额“万元”FAIL 用例、AC-5207 `InvalidMetadata`/`FilenameMismatch` 跳过诊断、AC-5227 `security_list`/`calendar` 的 `--start/--end` 快照语义、AC-5302 `bar_interval` 逐项断言、AC-5315 `feature_intervals` 单测、AC-5323 30m 因子风洞注册。

### 6.4 本轮补齐的证据

| AC | 补的测试 |
| --- | --- |
| AC-5302 | `test_strategy_cli.py::test_list_reports_the_interval_of_each_lightgbm_strategy`（逐项断言 `1d`/`30m`/`1M`） |
| AC-5207 | `test_provider_cli.py::test_discovery_reports_an_invalid_provider_id`、`::test_discovery_reports_a_duplicate_provider_id` |
| AC-5227 | `test_provider_sync.py::test_calendar_window_filters_returned_rows_without_changing_the_snapshot` |
| AC-5204 | `test_compare.py::test_amount_hint_mentions_kilo_yuan_when_reported_in_ten_thousands` |
| AC-5315 | `test_strategy_gate.py::test_feature_intervals_records_each_factors_source_interval`、`::test_feature_intervals_is_empty_for_no_factors` |
| AC-5225 | `test_builtin.py::test_builtin_tushare_bars_passes_the_full_wind_tunnel`（SH/SZ/SH+SZ/SH+SZ+BJ 四参数）；`test_sample_case_coverage.py` 的北交所钉住用例（D-37） |

### 6.5 发现但未擅自处理

| # | 项 | 证据 | 建议 |
| --- | --- | --- | --- |
| B5 | **AC-5218 的“剩余预算”未实现** | `minute30_plan` 只有 `note` 文案与北交所提示；`wizard_sync` 只写 `minute30_progress`/`minute30_error`，没有 BaoStock 剩余额度字段或渲染 | 需维护者确认该条是否降级为“展示进度与北交所提示即可”，或排入后续版本 |
| B6 | **`DuplicateProviderId` 是死分支** | 发现阶段要求 `文件名 == provider_id`，重复 id 会先被判 `FilenameMismatch`；实测两个文件声明同一 id 时只报 `FilenameMismatch`，`DUPLICATE_PROVIDER_ID` 永不触发 | 保留防御分支即可（无需改代码），但 AC-5207 的“重复 provider_id 独立诊断”在字面上不可达；已用 `FilenameMismatch` 覆盖“同一 id 不产生两个 Provider”的实质要求 |
| B7 | **AC-5323 的“通过因子风洞 30m 路径”不可达** | 五个 30m 因子是 `quantide/factors/minute_factors.py` 里的纯函数，未实现为 `FactorPlugin`，`discover_factor_plugins` 看不到它们；因子风洞对内置 30m 因子无入口 | (a) 把五个因子包装成 `bar_interval="30m"` 的插件并纳入风洞；(b) 修订 AC-5323 为“由金标准函数级断言覆盖（`test_minute_factors.py` 9 项）”，风洞路径记为 v0.6 | (b)：包装成插件会改变内置因子注册表与 ML 默认因子清单，影响面大于本条的收益 |

## 7. AC 总表结论（2026-11-26 收尾后）

机器矩阵 `quantide/audit/acceptance.py` 现覆盖 AC-40xx/50xx/52xx/53xx（D-45），`run_v05_acceptance.py` 的 v0.5 scope 为 AC-50/52/53 共 **80** 项。

| 版本 | 条目 | 已覆盖 | 部分覆盖 | 缺失 | 待维护者 |
| --- | --- | --- | --- | --- | --- |
| v0.5-001 | 26（AC-5009/5010 已撤销，不计） | 26 | 0 | 0 | 0 |
| v0.5-002 | 27 | 26 | 1（AC-5205） | 0 | 0 |
| v0.5-003 | 27 | 27 | 0 | 0 | 0 |

说明（逐项裁决见 D-39～D-47）：
- AC-5205 的“部分覆盖”是**测试形态**问题（oracle 在测试内实现，生产侧没有 `securities_on` 独立入口），不是功能缺失，矩阵绑定到 capability 成员测试。
- AC-5218 按 D-44 修订为“后台任务 + 进度 + 北交所提示”，剩余预算记为 v0.6；矩阵已绑定。
- AC-5307 按 D-42 修订为口径判定；L3 检查实现为警告级并绑定；样本 `000040.SZ 2024-07-10` 因 BaoStock 不可达未能重取核实（见 §6.2 B3），未改样本。
- AC-5315 按 D-40 实现（30m/1M 可引用 1d，1d 拒绝 30m），矩阵已绑定。
- AC-5323 按 D-43 改为金标准函数级断言（`test_minute_factors.py` 9 项），风洞路径记 v0.6。
- AC-5325 按 D-41 拆分：预设记录来源周期由 D-40 在 v0.5 完成，消融/SHAP 记 v0.6。

## 8. e2e 状态

全量 `tests/e2e`（2026-11-26 收尾态）：见本轮最终验证数字（下文 §9）。此前的“跨文件测试污染”已由 11-25 的 `fetch_missing=False` 修复消除，不再复现。

**22 个 skip 逐条说明（R-19）**：
- 18 个来自合成夹具缺失（`tests/assets/synthetic/` 被 `.gitignore` 忽略，生成器 `tests/e2e/fixtures/generate_synthetic.py` 产出的日线夹具约 3 MB，不提交）：`test_fr_014_calendar.py` 13 个、`test_fr_011_day_strategy.py` 4 个、`test_fr_013_risk_strategy.py` 1 个。
- 3 个占位跳过（FR-125、FR-360、backtest runner 拒测）已按 R-19 改为带原因的 `xfail(strict=False)`。
- 1 个条件跳过（`test_http_broker_api.py` 无策略发现时）。
- 质量门禁 `tests/quality/test_e2e_skip_reasons.py` 固定上述跳过原因，新增无原因跳过会失败。

## 9. 2026-11-26 收尾（D-39～D-49 / R-01～R-19）

分支 `codex/v05-003-multi-interval`。提交按主题分组（`7ace007` D-47/D-39/D-40/R-01..R-11；`9cc047f` R-12..R-18；`25902f7` D-45/R-19）。未 push、未 merge、未打 tag、未改版本号。

### 9.1 已修（每条有测试）

| 项 | 结果 | 关键测试 |
| --- | --- | --- |
| D-47 收盘前 n 分钟 | 已修 | `test_execution_plan_paths.py::test_cheat_on_close_decides_n_minutes_before_the_close`、`::test_thirty_minute_lead_minutes_cap_is_29`、`::test_no_decision_time_literal_remains_under_quantide` |
| D-39 跨周期可用性 | 已修 | `test_d39_cross_interval_alignment.py`（10 项） |
| D-40 跨周期注册/预设 | 已修 | `test_plugins.py::test_thirty_minute_strategy_may_select_daily_factors`、`test_v05_factor_presets.py::test_preset_records_source_intervals_and_binds_them_in_the_hash` |
| R-01 用户侧指纹 | 已修 | `test_r01_user_source_fingerprint.py`（8 项） |
| R-02 JSON 回传 | 已修 | `test_r02_json_transport.py`（11 项） |
| R-03 抄答案拦截 | 已修 | `test_static_scan.py::test_answer_key_imports_are_rejected`、`::test_dynamic_execution_is_rejected`、`::test_a_provider_that_copies_the_answer_is_fail` |
| R-04 全量配置入指纹 + stamp_tax | 已修 | `test_strategy_gate.py::test_strategy_params_signs_a_non_allowlisted_decision_key`、`::test_stamp_tax_alias_is_folded_into_stamp_duty` |
| R-05 仿真重启门禁 | 已修 | `test_r05_restart_gate.py`（5 项） |
| R-06 部署竞态 | 已修 | `test_r06_deploy_lock.py`（2 项） |
| R-07 报告读改写加锁 | 已修 | `test_strategy_reports.py::test_concurrent_writers_do_not_drop_a_verdict`、`::test_by_fingerprint_is_bounded_per_strategy` |
| R-09 预热声明 | 已修 | `test_local_market_snapshot.py::test_a_partial_warmup_is_refused_not_silently_shortened` |
| R-10 15:00 扰动规则 | 已修 | `test_strategy_engine.py::test_the_last_slot_daily_bar_is_invisible_by_default`、`::test_the_last_slot_daily_bar_is_visible_under_cheat_on_close` |
| R-11 指数成分入重放 | 已修 | `_isolate_index_weight`（离线重放读 scratch 副本） |
| R-13 注册表损坏即拒绝 | 已修 | `test_registry.py::test_corrupt_registry_file_raises_not_silently_empty` |
| R-14 源缺失即 STALE | 已修 | `test_readiness.py::test_registered_provider_without_source_is_stale_not_ready` |
| R-15 越界市场行拒写 | 已修 | `test_provider_sync.py::test_out_of_market_rows_are_refused_not_written` |
| R-16 非写入数据集报 0 | 已修 | `test_provider_sync.py::test_non_writable_dataset_reports_zero_rows` |
| R-17 security_history 不裁剪 | 已修 | `test_readiness.py::test_security_history_keeps_still_valid_rows_from_old_partitions` |
| R-18 异步路由不阻塞 | 已修 | datasource `run_blocking`、gate recheck `run_blocking` |
| R-19 e2e skip | 已修（部分） | `tests/quality/test_e2e_skip_reasons.py`；3 个占位改 xfail |
| D-45 52xx/53xx 矩阵 | 已修 | `acceptance_v05_002.py`/`acceptance_v05_003.py`；v0.5 scope 80 项 |
| D-48 框架不进指纹 | 已修 | 同 R-01 |

### 9.2 未能复现 / 未执行

- **D-42 样本 `000040.SZ 2024-07-10` 修正未执行**：本机无法连接 BaoStock（`baostock.com:10030` 连接超时），硬约束要求“先从 BaoStock 重新取数核实，不得手工伪造”，故未改样本。L3 检查本身按 D-42 口径实现并有测试。
- **R-12 完整（市场 × 交易日）覆盖**：仅实现“损坏分区记为 gap”；按（市场 × 交易日）逐格覆盖会推翻现有“窗口内有一行即覆盖”的已钉住契约测试，留待维护者裁决。

### 9.3 待维护者

| # | 项 | 说明 |
| --- | --- | --- |
| W-1 | D-42 样本重取 | 需在能连 BaoStock 的环境重新取 `000040.SZ 2024-07-10` 的 30m；若确无成交 bar，改 `case`/`price_status` 标注并重算 manifest sha256。 |
| W-2 | R-12 逐格覆盖 | 是否把 readiness 覆盖从“窗口内有行”改为“按（市场 × 交易日）”，会改动 AC-5221 与多条 readiness 测试的语义，需维护者裁决。 |
| W-3 | R-08 幸存者偏差 | 风洞重放的自动股票池仍按“窗口内逐日完整”过滤（`_covered_universe`），剔除停牌/次新/退市。改为按决策日可见的上市/退市日确定并显式表示停牌，会改变重放语义与签名，需维护者裁决（改动面最大）。 |
| W-4 | R-05 实盘半边 | 社区版 `require_live_trading()` 一律拒绝实盘，`deploy_to_live` 的风洞门禁未加（仅仿真已加）。按工单，实盘半边记 v0.6。 |
| W-5 | R-11 指数成分入签名 | 已把成分存储复制进 scratch 重放市场，但窗口内成分快照尚未纳入 `LocalMarketSnapshot` 摘要（`write_local_market` 不写 index_weight）。纳入需扩展签名格式，需维护者裁决。 |
| W-6 | R-01 收窄范围 | 按 D-48，`quantide/` 框架模块不进指纹，靠文档声明“不支持修改”。需在 `docs/strategies.md` 与策略 Skill 补充该声明（本轮已改文档，待复核措辞）。 |

### 9.4 最终验证数字（2026-11-26）

- `tests/unit` + `tests/ground_truth` + `tests/quality`：**6480 passed, 3 skipped, 0 failed**（885s）。
- `tests/e2e`：**299 passed, 19 skipped, 21 deselected, 3 xfailed, 0 failed, 0 error**（577s）。19 skipped + 3 xfailed = 原 22 skipped（R-19：3 个占位改 xfail）。
- `check_quality` 四项 PASS；`mypy quantide` 481 文件无错；`--check-layout` 通过；`git diff --check` 干净。
- `run_v05_acceptance.py`：**631 passed，80/80 covered**（AC-50: 26/26、AC-52: 27/27、AC-53: 27/27），scope=v05，pending=[]；输出 `/tmp/millionaire-v05/junit.xml` 与 `matrix.json`。

### 9.5 未修的 P2（记入 v0.6）

R-20（本地默认配置不禁网，维护者裁决保持现状）；清单 P2 项（快照摘要依赖 `polars.hash_rows`、`lightgbm_1d` 漏 `daily_basic`、AI 自报 `STRATEGY_ID` 越权写报告键、CLI `strategy check --backtest` 退出码只看报告状态、provider check 会 import 同目录 `.py` 等）全部保持现状并写入发布说明 v0.6 计划。
| W-7 | D-40 1M 预设驱动因子 | 注册表已放开 1M→1d；但 `LightGBM1MStrategy` 的模型用月度特征（momentum/volatility/last_return），把任意预设因子接入月度特征面板是 v0.6 工作。1M 暂不设 `SUPPORTS_FEATURE_SELECTION`，避免预设被静默忽略。 |
