# v0.5 发布就绪核对（2026-11-25 起草，2026-11-27 回归更新）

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
| AC-5205 | `tests/ground_truth/datasets/test_schema_oracles.py::test_securities_on_matches_hand_calculated_interval`、`quantide/service/local_market_rules.py` | 已覆盖（Oracle 参考实现与生产 `local_market_rules` 上下市生命周期过滤对齐） |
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
| AC-5218 | `test_minute30_plan.py`、`test_minute30_wizard.py`、`test_init_wizard.py::test_run_data_sync_downloads_the_example_pool_after_core_init`、`tests/e2e/web/test_init_wizard_tushare.py::test_init_wizard_default_example_pool_downloads_only_30_assets_in_separate_task` | **已覆盖（D-44）**：`all_shsz` 有后台任务与北交所提示，BaoStock 剩余预算因上游无公开额度接口记为 v0.6 |
| AC-5219 | `tests/e2e/test_v05_provider_workshop.py::test_skill_closed_loop_init_check_fix_register_sync` | 已覆盖 |
| AC-5220 | `test_store.py::test_write_aux_*` / `::test_merge_daily_*`、`test_builtin.py::test_baostock_declares_only_30m_and_no_limit` | 已覆盖 |
| AC-5221 | `test_readiness.py`、`test_run_readiness.py`、`test_research_cli.py` 的 `INSUFFICIENT_DATA` 信封、`test_strategy.py` 的 Web 拦截、`tests/e2e/web/test_{daily,30m,monthly}_gate_recheck_journey.py` | 已覆盖（R-12 已改为按 `(market × trading_day)` 核验覆盖） |
| AC-5222 | `test_provider_panel.py`、`tests/e2e/web/test_provider_web_isolation.py` | 已覆盖 |
| AC-5223 | 全量离线 + 门禁 | 已覆盖 |
| AC-5224 | — | **已撤销**（`v0.5-002/acceptance.md` 编号跳空，`decision="spec-numbering-gap"`） |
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
| AC-5307 | `ground_truth/datasets/test_schema_oracles.py::test_minute_slots_match_eight_closed_bars`、`test_builtin.py` 30m 映射、`quantide/data/datasets/consistency.py`、`test_minute_daily_consistency.py` | **已覆盖（D-42）**：已实现 30m 聚合与日线一致性检查、风洞 L3 非阻塞 warn 及向导/CLI/Web/AI/策略报告全链路接入；现有 v2 样本中仅 `000040.SZ 2024-07-10` 报 warn（待联网重抓 W-1） |
| AC-5308 | `test_intraday_labels.py::test_availability_*`、`test_strategy_engine.py::test_replay_accepts_a_next_day_sell` | 已覆盖 |
| AC-5309 | `test_strategy_engine_tunnel.py::test_overselling_at_fill_time_fails_the_account_check`、`MUT-5302` | 已覆盖 |
| AC-5310 | `test_backtest_broker.py::test_buy_minute_rejects_when_fully_locked_at_up_limit`、`::test_sell_minute_rejects_when_fully_locked_at_down_limit`、`::test_sell_minute_fills_at_down_limit_when_not_fully_locked`、`test_strategy_engine.py::test_reduce_orders_keeps_unfilled_intents` | 已覆盖（限价缺失时 `backtest_orders` 抛 `NoDataForMatch` 并写 `status_msg`，下一根重新决策） |
| AC-5311 | `test_strategy_engine.py::test_perturbation_only_touches_bars_after_the_cutoff`、`test_minute_factors.py::test_alignment_never_leaks_the_same_day_value`、`test_lightgbm_30m.py::test_d39_training_excludes_rows_with_null_or_nan_cross_interval_factors` | 已覆盖（含 D-39 按交易日历取前一交易日及训练前剔除 null/NaN 行） |
| AC-5312 | `test_intraday_labels.py::test_purge_keeps_only_matured_exits`、`::test_purge_compares_an_aware_decision_time_on_the_exchange_clock` | 已覆盖 |
| AC-5313 | `test_lightgbm_1d.py::test_required_datasets_match_the_columns_the_strategy_reads`、`test_readiness.py::test_require_strategy_ready_*`（4 项） | 已覆盖 |
| AC-5314 | `test_lightgbm_1m.py`、`ground_truth/datasets/test_monthly_rank.py` | 已覆盖 |
| AC-5315 | `test_lightgbm_30m.py::test_n2_preset_with_non_default_and_plugin_daily_factors_runs_without_crashing`、`::test_n2_thirty_minute_plugin_factor_is_computed_as_30m_not_d1`、`test_strategy_gate.py::test_d40_gate_scope_matches_lightgbm_30m_features_and_plugin_edits`、`test_v05_factor_presets.py::test_d40_preset_records_alignment_rule_in_hash_and_reads_legacy_json` | **已覆盖（D-40，1M 预设暂推 v0.6 待维护者确认）**：30m 已支持通过预设选用任意 1d 内置/插件及 30m 插件因子，预设哈希含 `alignment_rule` 且门禁范围与策略实际使用一致 |
| AC-5316 | `test_strategy_wind_tunnel.py::test_zero_trade_smoke_is_inconclusive`、`test_strategy_engine_tunnel.py::test_every_builtin_ml_strategy_passes_the_real_tunnel` | 已覆盖 |
| AC-5317 | `test_strategy_wind_tunnel.py::test_badge_is_stale_when_fingerprint_moves`、`test_strategy_gate.py::test_editing_one_bar_turns_the_pass_stale` | 已覆盖 |
| AC-5318 | `test_strategy_wind_tunnel.py::test_simulation_gate_blocks_every_non_pass`（4 参数）、`test_strategy_gate.py::test_deploy_to_paper_is_blocked_without_a_current_pass`、`MUT-5306`、`tests/e2e/web/test_{daily,30m,monthly}_gate_recheck_journey.py` | 已覆盖 |
| AC-5319 | `test_ai_strategy_tools.py`（12 项）、`test_ai_workbench.py::test_strategy_session_uses_the_strategy_tool_set`、`tests/e2e/test_v05_provider_workshop.py::test_web_strategy_studio_closed_loop_with_mock_model` | 已覆盖 |
| AC-5320 | `test_strategy_cli.py::test_check_output_is_strict_json`、`skills/millionaire-strategy-authoring/SKILL.md` | 已覆盖 |
| AC-5321 | 全量离线 + 门禁 | 已覆盖 |
| AC-5322 | `test_strategy_timing_budget.py::test_single_slot_p95_is_inside_the_budget` | 已覆盖 |
| AC-5323 | `tests/ground_truth/datasets/test_minute_factors.py`（精确节点绑定，共 9 项） | **已覆盖（D-43）**：五个 30m 内置因子的 ID/公式/预热/分组/无未来 bar 由金标准断言覆盖，30m 插件因子并接入 `compute_feature_panel`；内置 30m 因子插件化入风洞记 v0.6 |
| AC-5324 | `test_lightgbm_30m.py::test_contract_declares_30m_and_the_full_dataset_set`、`test_lightgbm_1m.py::test_required_datasets_are_declared` | 已覆盖（日线每 20 交易日 / 750 日的默认值无独立断言） |
| AC-5325 | — | **已延后（D-41，拟 v0.6）**：`FactorPreset` 已通过 D-40 记录 `feature_intervals`/`alignment_rule` 并支撑 30m 预设因子；跨周期子集消融与 SHAP 记 v0.6 |
| AC-5326 | `test_strategy_parity.py::test_each_ml_strategy_has_shadow_run_evidence`、`test_shadow_30m_ml.py::test_restart_continues_without_re_filling_or_skipping` | 已覆盖 |
| AC-5327 | `test_strategy_parity.py::test_the_three_ml_strategies_fill_identically_in_backtest_and_paper` | 已覆盖 |

## 6. 发布阻塞清单

### 6.1 已决定（不再是阻塞）

| 项 | 决定 |
| --- | --- |
| 北交所 `bars:1d` 缺 `suspended`/`resumed`（AC-5225 在 BJ-only 上不成立） | **已决定：v0.5 已知限制，v0.6 处理（D-37）**。已补钉住测试、AC 加注、文档“已知限制”小节 |
| AC-5301/5302 的 `STRATEGY_ID` 命名 | **已决定：保留类名（D-38，沿用 D-23），修订 AC/spec/interfaces 文字**。模板名与文件名维持 snake_case |

### 6.2 仍待维护者确认

| # | 项 | 现状与依据 | 可选方案 | 推荐 |
| --- | --- | --- | --- | --- |
| M1 | **30m `cheat_on_close` 在 v0.5 禁用（N-1）** | 回测曾对 15:00 槽位放行当日完整日线造成前视，v0.5 显式拒绝 30m + `cheat_on_close`（`8d4404e`） | 维持 v0.5 禁用并规划 v0.6 重设 / 立即重设计盘中规则 | 维持 v0.5 禁用、v0.6 再行设计（待确认） |
| M2 | **1M 预设驱动因子暂推 v0.6（D-40）** | 30m 预设、null 行剔除与门禁对齐已落地（`6eb13b6`），1M 预设延后（`AC-5315` 已加决策说明） | 延至 v0.6 / 在 v0.5 补齐 1M 预设 | 暂推 v0.6（待确认） |
| M3 | **仿真重启指纹校验（R-05）与 R-12 覆盖语义** | R-05 仿真重启改用持久化 `gate_fingerprint` + `PASS` 报告核验（`053b7e5`）；R-12 按 `(market × trading_day)` 统计覆盖（`cae2f3d`） | 确认保留现有方案 / 调整边界 | 确认保留并在行为变更记录（待确认） |
| M4 | **`000040.SZ 2024-07-10` 样本重抓（W-1）** | `baostock.com:10030` 离线环境不可达，未重抓；D-42 按既有 v2 样本正确发出非阻塞 warn（`a59c450`） | 联网后重抓比对 / 保留现样本仅作 warn 验证 | 保持现有 v2 样本并在有网环境确认 W-1 |

*(注：原 §6.2 阻塞项 B1–B4 已分别按 D-41 延后 AC-5325、D-40 开放 30m 跨周期预设、D-42 实现 L3 一致性检查、D-45 落盘 `acceptance_v05_002.py`/`003.py` 机器矩阵与精确节点校验。)*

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
| B5 | **AC-5218 的“剩余预算”未实现（已按 D-44 归档至 v0.6）** | `minute30_plan` 只有 `note` 文案与北交所提示；`wizard_sync` 只写 `minute30_progress`/`minute30_error`，没有 BaoStock 剩余额度字段或渲染 | 维护者已按 D-44 裁决保留进度与北交所提示，剩余预算排入 v0.6 |
| B6 | **`DuplicateProviderId` 是死分支** | 发现阶段要求 `文件名 == provider_id`，重复 id 会先被判 `FilenameMismatch`；实测两个文件声明同一 id 时只报 `FilenameMismatch`，`DUPLICATE_PROVIDER_ID` 永不触发 | 保留防御分支即可（无需改代码），已用 `FilenameMismatch` 覆盖“同一 id 不产生两个 Provider”的实质要求 |
| B7 | **AC-5323 的“内置 30m 因子风洞 30m 路径”（已按 D-43 归档）** | 五个内置 30m 因子为 `quantide/factors/minute_factors.py` 里的纯函数；回归后已由 `test_minute_factors.py` 9 项金标准覆盖，且 30m 插件因子已接入 `compute_feature_panel`（`6eb13b6`） | 内置 30m 因子插件化入风洞记 v0.6（D-43） |

## 7. AC 总表结论（2026-11-27 回归收尾后）

机器矩阵 `quantide/audit/acceptance.py`（`schema_version="1.4.0"`）覆盖 AC-40xx/50xx/52xx/53xx（D-45），`run_v05_acceptance.py` 的 `scope="v05"` 共 **81** 项（其中 `active_total=79`、`withdrawn=1` [`AC-5224`]、`deferred=1` [`AC-5325`]），且每条 active 证据均绑定可独立收集的精确 `file::test` 节点（见 `tests/quality/test_acceptance_baseline.py`）。

| 版本 | 总条目 | 有效条目 | 已覆盖 | 已延后 | 已撤销 | 待补充 |
| --- | --- | --- | --- | --- | --- | --- |
| v0.5-001 | 26 | 26 | 26 | 0 | 0 | 0 |
| v0.5-002 | 28 | 27 | 27 | 0 | 1（AC-5224 编号跳空） | 0 |
| v0.5-003 | 27 | 26 | 26 | 1（AC-5325 / D-41） | 0 | 0 |
| **合计** | **81** | **79** | **79** | **1** | **1** | **0** |

说明（逐项裁决与回归状态）：
- AC-5205：Oracle 参考实现与生产 `local_market_rules` 上下市生命周期过滤对齐，矩阵已绑定精确测试节点。
- AC-5218 按 D-44 修订为“后台任务 + 进度 + 北交所提示”，剩余预算记为 v0.6；矩阵已绑定。
- AC-5224 为 `v0.5-002/acceptance.md` 编号跳空，矩阵显式记为 `withdrawn`（`decision="spec-numbering-gap"`），不计入 `active_total`。
- AC-5307 按 D-42 实现 30m 聚合与日线一致性 L3 非阻塞 `WARN` 检查及全链路展示；样本 `000040.SZ 2024-07-10` 因 BaoStock 离线不可达未能重取核实（见 §6.2 M4）。
- AC-5315 按 D-40 实现 30m 通过预设选用任意 1d 内置/插件及 30m 插件因子（1M 预设延至 v0.6 待维护者确认；1d 拒绝 30m），矩阵已绑定。
- AC-5323 按 D-43 改为金标准函数级断言（`test_minute_factors.py` 9 项，30m 插件因子已接入 `compute_feature_panel`），内置 30m 因子风洞路径记 v0.6。
- AC-5325 按 D-41 延后至 v0.6，矩阵显式记为 `deferred`（`decision="D-41"`），不计入 `covered`。

## 8. e2e 状态

全量 `tests/e2e`（2026-11-27 回归收尾，`1d352c2`）：**320 passed, 21 deselected, 0 failed, 0 skipped, 0 xfailed**（543.70s；21 deselected 为 `private_only`/`e2e_live_smoke`）。R-19 已通过 `tests/e2e/conftest.py` 的 `synthetic_assets_dir` session 夹具实时生成合成资产，原 18 个夹具 skip 与 3 个 `xfail` 占位已全部转为真实断言并由 `tests/quality/test_e2e_skip_reasons.py` 守卫（`_ALLOWED_SKIP_REASONS = ()`）；另全量单测剩余 2 个 skip 位于 `tests/unit/quantide/web/pages/test_v0204_b08_strategy_helpers.py::{test_empty_history_frame, test_gateway_broker_basic}`（`GatewayBroker not importable without live app context`）。

## 9. 2026-11-27 回归收尾（6a7741f → 1d352c2）

分支 `codex/v05-003-multi-interval`。回归修复提交为 `0ef6ebf`、`8d4404e`、`6837aa5`、`053b7e5`、`cae2f3d`、`d0d7ff5`、`6eb13b6`、`a59c450`、`1d352c2`；未 push、未 merge、未打 tag、未改版本号 `0.3.1`。逐批提交与精准 `file::test` 证据、旧基线负向复现详见 [VERIFICATION-REPORT.md](file:///Users/openclaw/workspace/millionaire/.louke/project/reviews/2026-11-27/VERIFICATION-REPORT.md)。

### 9.1 已修汇总（均含精准节点测试与旧基线反向验证）

| 批次 / Commit | 修复范围 | 关键落点 |
| --- | --- | --- |
| Batch 1 (`0ef6ebf`) | R-03 Step 1 | `static_scan.py` 严格白名单、禁 `importlib`/`builtins`/包属性/相对导入、升级 `SCAN_VERSION="1.2.0"` 与 `CHECKER_VERSION="1.1.0+scan-1.2.0"` |
| Batch 2 (`8d4404e`) | N-1 | 显式拒绝 30m `cheat_on_close`（拟 v0.6 待确认），移除 `_ml_intraday.py` 与 `strategy_market.py` 的 15:00 当日例外 |
| Batch 3 (`6837aa5`) | D-47 / R-10 | `Calendar` 驱动收盘时间、校验类声明提前分钟、全调用点透传 `strategy_cls`、AST 决策时间扫描门禁、策略类加载失败 fail-closed |
| Batch 4 (`053b7e5`) | N-3/N-4/N-5/N-6/N-10/N-11/R-04/R-05/R-10 | 消除恢复假 STALE、保留历史 `cheat_on_close_time`、32 指纹保留已部署运行态、`_deploy_lock` 全程加锁、统一 `stamp_tax` 并拒冲突别名、读取有效 `config` 预热并去 rules 80 日下限、部署拒空回测并持久化 `gate_fingerprint` 供重启核验、影子任务 fail-closed |
| Batch 5 (`cae2f3d`) | N-7/N-8/N-9/N-12/R-01/R-12/R-16/R-18/§C | sidecar 父进程分配与 `O_NOFOLLOW`/64MB 禁 `memory_map`、`ProviderRegistryError` 自救提示、持久化自定义 `source_path`、按 `(market × trading_day)` 统计覆盖与单遍读取 `aux`/`security_history` 坏分区报错、`provider sync` `not_writable`/`partial`/`failed` 切片报告、Web 异步与 TTL 缓存、R-01 AST 多导入/相对导入/包追踪、修复 4 项弱测试 |
| Batch 6 (`d0d7ff5`) | R-08 / R-11 | `local_market_rules.py` 去幸存者偏差并签名停牌与 `index_weight` 切片、`ensure_bar_tradable` 拒撮合停牌 bar |
| Batch 7 (`6eb13b6`) | N-2 / D-39 / D-40 | 30m 预设支持任意 1d 内置/插件及 30m 插件因子、训练剔除 null/NaN 跨周期行、`FactorPreset` 含 `alignment_rule`、对齐门禁因子（1M 预设拟 v0.6 待确认） |
| Batch 8 (`a59c450`) + `1d352c2` | D-42 / D-45 / R-19 | `consistency.py` + 风洞 L3 非阻塞 warn + 五端联动与徽章、`AC-5224` 撤销与 `AC-5325` 延后 + 全量 `file::test` 绑定、自动生成合成 e2e 夹具清空合成跳过与占位 xfail、`ShadowLedgerWorker` 适配 |

### 9.2 未能执行 / 环境限制

- **D-42 样本 `000040.SZ 2024-07-10` BaoStock 重抓（W-1）**：离线环境 `baostock.com:10030` 不可达，保留未改动 v2 样本；L3 检查已落地且仅对该停牌样本报 warn。

### 9.3 仍待维护者确认与 v0.6 计划

| # | 项 | 性质 | 说明 |
| --- | --- | --- | --- |
| M1 | N-1 30m `cheat_on_close` | 待确认 | v0.5 显式禁用以避免 15:00 当日日线前视，拟 v0.6 重设盘中规则后开放 |
| M2 | D-40 1M 预设驱动因子 | 待确认 | 30m 已支持，1M 暂维持内部固定特征，预设驱动拟 v0.6 接入 |
| M3 | R-05 重启指纹核验与 R-12 覆盖口径 | 待确认 | 重启校验持久化 `gate_fingerprint` + `PASS` 报告（升级不自动恢复）；readiness 改为逐 `(market × trading_day)` 统计 |
| M4 | W-1 `000040.SZ 2024-07-10` 实盘样本 | 待联网确认 | 联网访问 BaoStock 核实该日 30m 是否有真实成交 |
| V1 | R-03 Step 2 / R-05 实盘 / D-41 / D-43 / D-44 / D-49 / 余留 P2 | 规划 v0.6 | 含独立进程对照、实盘门禁（CE 已拒单）、跨周期消融 `AC-5325`、30m 内置因子插件化、剩余预算、`dev_stubs` 移除、滑点后 tick 圆整等 |

### 9.4 最终验证数字（2026-11-27，`1d352c2`）

- `tests/unit` + `tests/ground_truth` + `tests/quality`（禁用外网）：**6641 passed, 2 skipped, 330 warnings, 4 subtests passed**（980.79s；2 个 skip 位于 `tests/unit/quantide/web/pages/test_v0204_b08_strategy_helpers.py::{test_empty_history_frame, test_gateway_broker_basic}`，`GatewayBroker not importable without live app context`）。
- `tests/e2e`（禁用外网）：**320 passed, 21 deselected, 0 failed, 0 skipped, 0 xfailed**（543.70s；21 deselected 为 `private_only`/`e2e_live_smoke`）。
- `check_quality` 四项 PASS（`lint-and-line-width`、`cognitive-complexity`、`duplication-and-size`、`web-payload`）；`mypy quantide` 483 文件无错；`--check-layout` 通过；`git diff --check` 干净；`mkdocs build --strict` 通过（0.30s）。
- `run_v05_acceptance.py`：**436 passed**，**79/79 active covered**（`total=81`：`AC-50` 26/26、`AC-52` 27/27 且 1 withdrawn [`AC-5224`]、`AC-53` 26/26 且 1 deferred [`AC-5325` / D-41]），`pending=[]`，`release_ready=True`；输出写入 artifacts 目录（`v05-acceptance-junit.xml` 与 `v05-acceptance-matrix.json`）。

### 9.5 未修的 P2（记入 v0.6）

R-20（本地默认配置不禁网，维护者裁决保持现状）；清单 P2 项（快照摘要依赖 `polars.hash_rows`、`lightgbm_1d` 漏 `daily_basic`、AI 自报 `STRATEGY_ID` 越权写报告键、CLI `strategy check --backtest` 退出码只看报告状态、provider check 会 import 同目录 `.py` 等）全部保持现状并写入发布说明 v0.6 计划。
