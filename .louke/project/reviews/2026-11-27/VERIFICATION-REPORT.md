# v0.5 回归修复验证报告（6a7741f → 1d352c2）

> **日期**：2026-11-27
> **分支**：`codex/v05-003-multi-interval`
> **回归基线**：`6a7741f`（对照 [REGRESSION-REVIEW-6a7741f.md](file:///Users/openclaw/workspace/millionaire/.louke/project/reviews/2026-11-26/REGRESSION-REVIEW-6a7741f.md) 与 [WORK-ORDER.md](file:///Users/openclaw/workspace/millionaire/.louke/project/reviews/2026-11-26/WORK-ORDER.md)）
> **验证提交头**：`1d352c2`（未 push、未 merge、未打 tag、未改动版本号 `0.3.1`）

---

## 1. 提交序列总览（Batch 1–8 + E2E 收尾）

| Commit | 主题 | 目标验证结果 | 旧基线反向验证（负向复现） |
| --- | --- | --- | --- |
| `0ef6ebf` | `fix(r03): enforce provider import allowlist and block bypasses` | 126 passed（`test_static_scan.py`、`test_provider_cli.py`、`test_builtin.py`） | 回退 `static_scan.py`/`wind_tunnel.py` 至 `6a7741f` 后，`test_check_rejects_static_scan_bypass_providers` 全部 5 组失败（`assert 0 == 3`） |
| `8d4404e` | `fix(n1): reject 30m cheat_on_close and remove 15:00 daily lookahead` | 20 passed（N-1 定向套件；子代理含 340 unit + 104 gt/e2e/audit；未改动 30m ground truth 数据） | 回退 4 个实现文件至 `0ef6ebf` 后，11 项 N-1 测试失败（`OLD_IMPL_EXIT=1`） |
| `6837aa5` | `feat(execution): calendar-driven session close, strict lead validation, and Batch 3 R-10 cleanup (D-47)` | 174 passed（含 70/70 `tests/ground_truth`、3/3 `test_dual_ma.py`） | 回退 3 个实现文件至 `8d4404e` 后，9 项定向检查失败（`OLD_IMPL_EXIT=1`），且旧 `ast.literal_eval` 扫描对 6 种变体均返回 `[]` |
| `053b7e5` | `fix(gate,runtime): resolve Batch 4 restore, fee, warmup, lock, and restart gate defects` | 127 passed | 回退 7 个实现文件至 `6837aa5` 后，行为回归复现（`'14:57' != '14:30'`、`2 != 1` 等，`OLD_IMPL_EXIT=1`） |
| `cae2f3d` | `fix(datasets,web,r01): harden sidecar, registry errors, readiness coverage, sync and async routes` | 158 passed | 回退 10 个实现文件至 `053b7e5` 后，16 项抽样检查失败（`OLD_IMPL_EXIT=1`）；R-14/R-17 修复后测试在 `77c40ee` worktree 下失败 |
| `d0d7ff5` | `fix(r08,r11): remove wind-tunnel survivorship bias and sign index weights` | 165 passed（含 70/70 `tests/ground_truth`）+ 4 passed（停牌+新股 replay/backtest 一致性与 `index_weight` 切片/门禁） | 回退 9 个实现文件至 `cae2f3d` 并移开 `local_market_rules.py` 后，5 项 R-08/R-11 测试失败（`OLD_IMPL_EXIT=1`） |
| `6eb13b6` | `fix(ml30m,d39,d40): support preset 30m/1d factors, drop null cross-interval training rows, and align preset/gate metadata` | 149 passed + 1 passed | 回退 9 个实现文件至 `d0d7ff5` 后，7 项新增 N-2/D-39/D-40 测试全部失败（`OLD_IMPL_EXIT=1`） |
| `a59c450` | `feat(d42,d45,r19): add 30m-daily consistency check, tighten AC matrix, and enable synthetic e2e fixtures` | 68 passed | 回退 7 个实现文件至 `6eb13b6` 并移开 `consistency.py` 后，6 项 D-42/D-45 检查失败（`OLD_IMPL_EXIT=1`） |
| `1d352c2` | `test(e2e): register ShadowLedgerWorker stub in strategy_loader for 30m shadow gate` | `tests/e2e/test_v05_30m_ledger.py` 6 passed（Batch 4 收紧 `shadow_intraday.py::_replay_strategy_cls` 后的测试桩适配，未改动生产代码） | — |

---

## 2. 审查条目逐项状态与测试证据

### 2.1 §A 回归审查新引入问题（N-1 ~ N-12）

| # | 等级 | 状态 | Commit | 核心改动与验证用例（节点 ID） |
| --- | --- | --- | --- | --- |
| N-1 | P0 | **已收口（v0.5 禁用 30m `cheat_on_close`，拟 v0.6 再开放，待维护者确认）** | `8d4404e` | `backtest_options.py::resolve_execution` 拒绝 30m + `cheat_on_close`；移除 `_ml_intraday.py` 与 `strategy_market.py` 的 `LAST_SLOT=15:00` 当日例外；Web/向导/优化/API/风洞捕获 `ValueError`。<br>证据：`test_execution_plan_paths.py::test_thirty_minute_cheat_on_close_is_rejected_regardless_of_lead_minutes`、`::test_n1_30m_config_cheat_on_close_is_rejected`、`::test_n1_30m_class_declared_cheat_on_close_is_rejected`、`::test_n1_1d_cheat_on_close_behaviour_is_unchanged`、`test_strategy_engine.py::test_the_last_slot_daily_bar_stays_invisible_even_with_cheat_on_close`、`::test_n1_30m_wind_tunnel_shocks_same_day_daily_bar_at_1500`、`test_d39_cross_interval_alignment.py::test_cheat_on_close_last_slot_reads_the_previous_day`、`::test_n1_30m_1500_slot_always_reads_d_minus_1_not_same_day`、`test_strategy.py::test_n1_web_backtest_run_rejects_30m_cheat_on_close_with_visible_error`、`::test_n1_web_backtest_modal_rejects_30m_cheat_on_close_class_without_500` |
| N-2 | P1 | **已修** | `6eb13b6` | `_ml_intraday.py` 计算预设中任意 1d 内置/插件因子及 30m 插件因子（经 `compute_feature_panel`）；`lightgbm_30m.py` 按 `factor_intervals_map` 拆分并显式传入列表，移除 `[:5]` 切片；`backtest_params.py`/`factor_picker.py`/`strategy_backtest_views.py` 保留 `DEFAULT_FEATURES`。<br>证据：`test_lightgbm_30m.py::test_n2_preset_with_non_default_and_plugin_daily_factors_runs_without_crashing`、`::test_n2_thirty_minute_plugin_factor_is_computed_as_30m_not_d1`、`test_backtest_params.py::test_default_backtest_params_lightgbm_30m_includes_minute_and_default_daily_factors`、`test_backtest_form_parsing.py::test_lightgbm_30m_wizard_defaults_preserve_minute_and_daily_factors` |
| N-3 | P1 | **已修** | `053b7e5` | 恢复时不再将 `cheat_on_close_lead_minutes` 回写进 `config`，并在 `strategy_gate.py` 归一化执行配置键，消除重启后假 `STALE`。<br>证据：`test_strategy_runtime_manager.py::test_restored_backtest_keeps_identical_gate_fingerprint` |
| N-4 | P1 | **已修** | `053b7e5` | `strategy_reports.py::_protected_fingerprints` 在按 `MAX_FINGERPRINTS_PER_STRATEGY = 32` 裁剪时保护已部署/已保存运行态使用的指纹。<br>证据：`test_strategy_reports.py::test_trim_fingerprints_preserves_deployed_runtime_fingerprint` |
| N-5 | P1 | **已修** | `053b7e5` | `start_strategy_runtime` 全程持有 `_deploy_lock` 跨越“检查未运行 → 门禁核验 → 启动循环”。<br>证据：`test_strategy_runtime_manager.py::test_concurrent_start_strategy_runtime_executes_once` |
| N-6 | P1 | **已修** | `053b7e5` | 见 R-04：`normalize_fee_keys` / `resolve_fee_config` 统一折叠 `stamp_tax` → `stamp_duty` 并覆盖门禁、回测、影子盘、仿真部署与重启路径。<br>证据：`test_backtest_params.py::test_stamp_tax_alias_unifies_runner_shadow_gate_paper_and_restart` |
| N-7 | P1 | **已修** | `cae2f3d` | `process_runner.py` 改为父进程分配 `work_dir`/sidecar 路径；`_read_bounded_regular_file` 使用 `lstat`、`O_NOFOLLOW`、`fstat`、64MB 上限拒绝伪造路径/符号链接/FIFO/设备文件，DataFrame sidecar 关闭 `memory_map`。<br>证据：`test_r02_json_transport.py::test_parent_rejects_forged_sidecar_paths`、`::test_parent_rejects_symlink_and_fifo_sidecars`、`::test_parent_enforces_sidecar_size_limit_before_reading`、`::test_dataframe_sidecar_disables_memory_map`、`::test_run_isolated_rejects_child_forged_dev_zero_sidecar` |
| N-8 | P1 | **已修** | `cae2f3d` | `registry.py::load_registry` 对结构非法 JSON 显式抛出 `ProviderRegistryError`；CLI/Panel/Datasource/Backtest 捕获并返回 `registry.json` 自救提示，不再 500 或静默丢记录。<br>证据：`test_registry.py::test_structurally_invalid_registry_json_raises_registry_error`、`test_provider_cli.py::test_cli_entry_points_handle_structurally_corrupt_registry_without_traceback`、`test_provider_panel.py::test_panel_renders_error_banner_with_registry_self_rescue` |
| N-9 | P1 | **已修** | `cae2f3d` | `ProviderRecord.source_path` 持久化并在 `readiness.py` 中优先解析自定义目录源文件。<br>证据：`test_registry.py::test_record_check_persists_custom_source_path`、`test_readiness.py::test_custom_directory_provider_is_ready_when_source_exists_and_stale_when_deleted` |
| N-10 | P1 | **已修** | `053b7e5` | `backtest_restore.py` 加载 `strategy_cls` 并优先保留历史持久化 `cheat_on_close_time`（如 `"14:30"`）；恢复既有回归测试断言。<br>证据：`test_strategy_runtime_manager.py::test_resolve_backtest_run_restores_class_declared_cheat_on_close` |
| N-11 | P1 | **已修** | `053b7e5` | `declared_warmup_sessions` 读取本次有效 `config`（含 `train_window`），移除对规则策略的 80 日硬下限，且 `_require_declared_warmup` / `_require_pre_window_bars` 在 `available == 0` 时同样拒绝。<br>证据：`test_strategy_gate.py::test_rule_strategy_is_not_capped_by_hardcoded_80_day_warmup`、`::test_config_train_window_override_enforces_matching_warmup`、`test_local_market_snapshot.py::test_zero_pre_window_history_raises_when_warmup_requested`、`::test_zero_warmup_succeeds_without_pre_window_history`、`::test_calendar_dates_before_bars_cannot_fake_warmup` |
| N-12 | P2 | **已修** | `cae2f3d`、`d0d7ff5` | `coverage.py::_read_parquet_result` 消除 bars 分区二次读取（`cae2f3d`）；`local_market_rules.py` 与 `strategy_gate.py` 修复 R-11 私有全局变量读取、异常吞没与全量成分库复制（`d0d7ff5`）。<br>证据：`test_readiness.py::test_bars_read_once_even_when_partition_is_corrupt`、`test_local_market_snapshot.py::test_window_index_weight_is_signed_materialized_and_scoped` |

### 2.2 §B 声称已修但原未到位项（含 round-2 阻塞/P1 项）

| 项 | 状态 | Commit | 核心改动与验证用例（节点 ID） |
| --- | --- | --- | --- |
| R-03 Step 1 | **已修（v0.5 AST 静态白名单，属 best-effort；Step 2 独立进程对照拟 v0.6）** | `0ef6ebf` | `static_scan.py` 收紧至 `ALLOWED_QUANTIDE_MODULES = {"quantide.data.datasets.ports", "quantide.data.datasets.schema", "quantide.data.datasets.errors"}`，拦截 `importlib`/`builtins`/`_imp`/`runpy`/`sys.modules`/`__builtins__`/包属性访问/相对导入；升 `SCAN_VERSION = "1.2.0"` 与 `CHECKER_VERSION = f"1.1.0+scan-{SCAN_VERSION}"`。<br>证据：`test_provider_cli.py::test_check_rejects_static_scan_bypass_providers`、`::test_check_allows_whitelisted_sdk_dotted_provider`、`test_static_scan.py::test_allowlist_and_bypass_vectors_are_rejected`、`::test_allowlisted_sdk_imports_and_safe_stdlib_are_allowed`、`::test_provider_template_and_doc_example_pass_static_scan` |
| D-47 | **已修** | `6837aa5` | `calendar.py` 增加 `_close_times` 覆盖接口（`set_close_time`/`set_session_close_times`/`session_close_time`）；`execution_clock.py` 全部由 `SESSION_CLOSE` 推导；校验类声明合法 `cheat_on_close_lead_minutes`；全调用点透传 `strategy_cls`；将决策时间扫描门禁升级为 AST `find_decision_time_literals` 并移除 `_GREP_ALLOWED`。<br>证据：`test_execution_clock.py::test_early_close_calendar_drives_decision_time_and_auction_window`、`::test_early_close_backtest_broker_auction_window`、`test_execution_plan_paths.py::test_no_decision_time_literal_remains_under_quantide`、`::test_decision_time_literal_scanner_catches_all_forms`、`::test_decision_time_literal_scanner_ignores_explanatory_docstrings`、`::test_class_declared_invalid_lead_minutes_raises` |
| R-10 | **已修** | `6837aa5`、`053b7e5` | 风洞与影子盘统一透传 `strategy_cls` 读取类声明执行合同；`strategy_engine.py::_resolve_strategy_class` 对非空错误路径抛 `TunnelEnvironmentError`；`strategy_tasks.py`/`shadow_intraday.py` 在缺失或加载失败时 fail-closed 记录失败信号。<br>证据：`test_execution_contract_unity.py::test_research_backtest_contract_reads_class_declared_execution`、`::test_shadow_broker_reads_class_declared_execution`、`::test_strategy_tasks_shadow_passes_strategy_cls_to_broker`、`::test_intraday_shadow_passes_strategy_cls_to_broker`、`test_strategy_engine.py::test_resolve_strategy_class_rejects_invalid_nonempty_paths`、`::test_market_for_rejects_bad_strategy_class_path`、`test_strategy_tasks.py::test_shadow_records_failed_signal_when_strategy_class_missing_or_load_fails`、`test_shadow_intraday.py::test_30m_shadow_records_failed_signal_when_strategy_class_missing` |
| D-39 | **已修** | `6eb13b6` | `_ml_intraday.py` 与 `lightgbm_30m.py` 通过 `_filter_valid_cross_interval` 在训练前排除跨周期列（`*_d1`/`*_d1_z`）为 null/NaN/非有限值的行，不再补 0 进入 `MinuteRankModel.fit`。<br>证据：`test_lightgbm_30m.py::test_d39_training_excludes_rows_with_null_or_nan_cross_interval_factors` |
| D-40 | **已修（1M 预设拟 v0.6，待维护者确认）** | `6eb13b6` | `FactorPreset` 记录 `alignment_rule` 并纳入哈希与旧 JSON 回填；`strategy_gate.py` 门禁检查的因子集合与 `LightGBM30mStrategy` 实际使用一致。<br>证据：`test_v05_factor_presets.py::test_d40_preset_records_alignment_rule_in_hash_and_reads_legacy_json`、`test_strategy_gate.py::test_d40_gate_scope_matches_lightgbm_30m_features_and_plugin_edits` |
| R-01 | **已修** | `cae2f3d` | `strategy_wind_tunnel.py` AST 导入追踪覆盖相对导入、包/子包与 `import a, b` 多模块。<br>证据：`test_r01_user_source_fingerprint.py::test_user_source_hash_covers_multi_import_relative_and_package_modules` |
| R-04 | **已修** | `053b7e5` | `backtest_params.py::{normalize_fee_keys, resolve_fee_config}` 统一归一化费率与滑点别名，并对冲突别名在所有入口抛错。<br>证据：`test_backtest_params.py::test_normalize_fee_keys_rejects_conflicting_stamp_aliases`、`::test_conflicting_fee_aliases_raise_across_gate_runner_shadow_and_restore`、`::test_stamp_tax_alias_unifies_runner_shadow_gate_paper_and_restart` |
| R-05 | **已修（CE 实盘入口已拒单、v0.6；重启指纹比对方案待维护者确认）** | `053b7e5` | 部署拒绝空 `source_backtest_portfolio_id`；spec 持久化 `gate_fingerprint` 与 `gate_snapshot`；重启将实时指纹与持久化 `gate_fingerprint` + `PASS` 报告比对而不重跑全市场风洞；无 `gate_fingerprint` 的旧 spec 降级 `blocked` 并写关键风控事件。<br>证据：`test_r05_restart_gate.py::test_empty_source_backtest_refused_on_paper_deploy_and_restart`、`::test_deploy_to_paper_persists_gate_fingerprint_and_snapshot`、`::test_restart_gate_verifies_fingerprint_without_full_wind_tunnel_replay`、`::test_legacy_spec_without_gate_fingerprint_refuses_cleanly_on_restore` |
| R-08 | **已修（已裁决发布阻塞项）** | `d0d7ff5` | `local_market_rules.py` 保留全生命周期（`list_date`/`delist_date`）与停牌资产，不再仅保留窗口有成交样本；停牌状态参与快照签名；`backtest_fill_prices.py::ensure_bar_tradable` 与 `backtest_orders.py` 在回测撮合拒绝停牌 bar（`TradingHaltedError`），使本地回放与正常回测对齐。<br>证据：`test_local_market_snapshot.py::test_auto_universe_keeps_suspended_newly_listed_and_delisted_assets`、`::test_suspension_state_and_suspended_bar_change_snapshot_digest`、`::test_explicit_universe_allows_suspension_and_ipo_but_rejects_true_gap`、`test_local_minute_snapshot.py::test_30m_auto_and_explicit_universe_keep_suspended_and_new_ipo_assets`、`test_local_monthly_snapshot.py::test_monthly_auto_and_explicit_universe_keep_suspended_and_new_ipo_assets`、`test_strategy_engine.py::test_e2e_local_replay_matches_normal_backtest_with_suspension_and_new_listing`、`test_strategy_gate.py::test_gate_allows_explicit_pool_with_suspension_and_names_real_gap` |
| R-11 | **已修（P1）** | `d0d7ff5` | `local_market_rules.py::slice_index_weight` 仅物化窗口+PIT 锚点 `index_weight.parquet` 并纳入快照签名，停止读私有全局变量、吞异常或全量复制。<br>证据：`test_local_market_snapshot.py::test_window_index_weight_is_signed_materialized_and_scoped`、`test_strategy_engine.py::test_offline_market_reads_only_materialized_index_weight_slice`、`test_strategy_gate.py::test_index_pit_gate_requires_index_weight_and_stales_on_edit` |
| R-12 | **已修（P1；覆盖语义变更待维护者确认）** | `cae2f3d` | `coverage.py` 单遍读取并记录 `aux`/`security_history`/`calendar`/`security_list`/坏分区 `corrupt_partition` 缺口，改为按 `(market × trading_day)` 检验覆盖而非单行即过。<br>证据：`test_readiness.py::test_corrupt_aux_security_history_calendar_and_security_list_report_gaps`、`::test_corrupt_daily_partition_during_aux_check_is_reported`、`::test_single_day_and_partial_window_do_not_pass_with_or_without_calendar`、`::test_multi_market_requires_each_market_to_cover_window_and_tz_aware_minute_passes` |
| R-16 | **已修** | `cae2f3d` | `provider_sync.py` 与 `store.py` 跟踪 `rows_received`、`not_writable`、`partial`/`failed` 并返回 `written_slices`/`failed_slices`。<br>证据：`test_provider_sync.py::test_multi_slice_partial_failure_is_reported_not_succeeded`、`test_provider_cli.py::test_cli_sync_non_writable_is_not_reported_as_ok`、`::test_cli_sync_partial_slice_failure_reports_written_and_failed_slices` |
| R-18 | **已修** | `cae2f3d` | `datasource.py` 保存路由改用 `run_blocking`；`provider_service.py` 加 mtime+5s TTL 发现缓存（失败不缓存）；`strategy_report_views.py` 状态轮询跳过市场全量扫描。<br>证据：`test_provider_panel.py::test_list_providers_isolated_caches_discovery_until_mtime_changes`、`::test_list_providers_isolated_does_not_cache_discovery_failures`、`test_wind_tunnel_ui.py::test_gate_status_polling_skips_market_scan_when_job_is_running_or_completed` |
| R-19 | **已修** | `a59c450` | `tests/e2e/conftest.py` 新增 session 级 `synthetic_assets_dir` 夹具（`tmp_path_factory` + `generate_all()`）；清空 e2e 合成跳过与 3 个 `xfail` 占位；收紧 `tests/quality/test_e2e_skip_reasons.py`（`_ALLOWED_SKIP_REASONS = ()`）；`broker.py::list_strategies` 自动加载内置策略。<br>证据：`test_e2e_skip_reasons.py::test_no_placeholder_xfails_in_e2e`、全量 `tests/e2e` 0 skipped / 0 xfailed |
| D-42 | **已修（`W-1` 实盘样本未联网重抓）** | `a59c450` | 新增 `consistency.py`、风洞 `L3.minute_daily_consistency`（非阻塞 warn）、向导/CLI/Web/AI 五入口一致持久化并在策略报告展示徽章；在未改动 v2 样本下测得 37 对可比样本中 36 对一致、仅对 `000040.SZ 2024-07-10` 停牌差异发 warn。<br>证据：`test_minute_daily_consistency.py::test_real_sample_v2_warns_only_on_000040_suspension_mismatch`、`::test_wind_tunnel_runs_l3_minute_daily_consistency_as_non_blocking_warn`、`::test_wizard_minute30_sync_runs_and_persists_consistency_report`、`::test_cli_enable_returns_and_persists_consistency_report`、`::test_web_enable_displays_consistency_report_on_datasource_page`、`::test_ai_enable_provider_tool_returns_consistency_report`、`::test_strategy_report_renders_nonblocking_yellow_badge_for_30m_warn`、`test_ai_provider_tools.py::test_tool_set_is_exactly_the_five_provider_tools` |
| D-45 | **已修** | `a59c450` | `acceptance.py` 增补 `AC-5224`（`withdrawn`/`spec-numbering-gap`）、`AC-5325`（`deferred`/`D-41`）、对齐规格 `requirement` 与 `decision`；拆分 `covered` 与 `deferred`/`withdrawn`；`acceptance_v05_002.py`/`003.py` 全量绑定精确 `file::test` 节点并加集合门禁。<br>证据：`test_acceptance_matrix.py::test_v05_002_and_003_entries_include_ac5224_decisions_and_spec_requirements`、`::test_deferred_and_withdrawn_never_count_toward_covered`、`test_acceptance_baseline.py::test_v05_active_evidence_requires_exact_node_selectors_and_matches_collection` |
| 其它（§C / 失败关闭） | **已修** | `cae2f3d`、`6837aa5` | 修复 R-14/R-17 等 4 项弱/条件测试；`_failed_wind_tunnel_ids` 与 `factor_audit.py::_load_records` 坏账本失败关闭。<br>证据：`test_factor_audit_badge.py::test_failed_wind_tunnel_lookup_fails_closed_on_corrupt_or_raising_store` |

---

## 3. 全量验证结论（HEAD = `1d352c2`）

- **`tests/unit + tests/ground_truth + tests/quality`**（`--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost`）：
  **`6641 passed, 2 skipped, 330 warnings, 4 subtests passed in 980.79s (0:16:20)`**。
  2 个 skip 均为 `tests/unit/quantide/web/pages/test_v0204_b08_strategy_helpers.py::{test_empty_history_frame, test_gateway_broker_basic}`（skip 原因：`GatewayBroker not importable without live app context`）。
- **`tests/e2e`**（`--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost`）：
  **`320 passed, 21 deselected, 1958 warnings in 543.70s (0:09:03)`**（`0 failed, 0 skipped, 0 xfailed`；21 项 deselected 为默认标记 `private_only`/`e2e_live_smoke`）。
- **`scripts/run_v05_acceptance.py`**：
  **`436 passed, 1723 warnings in 783.36s (0:13:03)`**；验收矩阵 `schema_version="1.4.0"`, `scope="v05"`, `total=81`, `active_total=79`, `covered=79`, `pending=[]`, `deferred=["AC-5325"]`, `withdrawn=["AC-5224"]`, `release_ready=True`（其中 `AC-50` 26/26、`AC-52` 27/27 有效且 1 条 withdrawn、`AC-53` 26/26 有效且 1 条 deferred）。
- **静态与仓库健康门禁**：
  - `.venv/bin/python -m scripts.check_quality`：4/4 PASS（`lint-and-line-width PASS`、`cognitive-complexity PASS`、`duplication-and-size PASS`、`web-payload PASS`；`quantide/web/auth/forms.py` 891 KB < 1100 KB）
  - `.venv/bin/python -m mypy quantide`：`Success: no issues found in 483 source files`
  - `.venv/bin/python -m scripts.artifact_paths --check-layout`：`Repository layout passed`
  - `git diff --check`：通过（exit 0）
  - `.venv/bin/mkdocs build --strict`：通过（0.30s）

---

## 4. 需维护者确认与明确延后项

1. **待维护者确认**：
   - N-1：v0.5 显式禁用 30 分钟 `cheat_on_close`（拟 v0.6 再行设计并开放）。
   - D-40：1M 预设驱动因子暂推至 v0.6。
   - R-05：仿真重启改为校验持久化 `gate_fingerprint` + `PASS` 报告，而不重跑全市场风洞。
   - R-12：`readiness` 覆盖度改为按 `(market × trading_day)` 统计而非“窗口内有 1 行即过”。
   - W-1：`000040.SZ 2024-07-10` BaoStock 跨源样本在离线环境未重抓（`baostock.com:10030` 不可达），当前 D-42 按既有 v2 样本正确发出 warn。
2. **明确规划至 v0.6**：
   - R-03 Step 2（独立进程实时对照）、R-05 实盘侧接入、D-41（`AC-5325` 跨周期因子消融）、D-43、D-44、D-49（移除生产代码中的 `dev_stubs`）、回测滑点后价未按 tick 圆整，以及余留 P2 优化（如 R-20 本地 socket 配置、`polars.hash_rows`、`lightgbm_1d` 的 `daily_basic` 等）。
