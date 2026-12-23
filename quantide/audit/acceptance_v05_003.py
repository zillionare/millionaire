"""Exact v0.5-003 acceptance evidence declarations (D-45).

One representative node set per AC-5301..AC-5327.  Withdrawn or deferred ACs
(AC-5325 ablation/SHAP under D-41, AC-5323 wind-tunnel path under D-43) are
explicitly marked with decisions and bound to the exact evidence that covers
their v0.5 scope.
"""

from __future__ import annotations


def _nodes(path: str, *names: str) -> tuple[str, ...]:
    return tuple(f"{path}::{name}" for name in names)


_U = "tests/unit/quantide"
_D = f"{_U}/data/datasets"
_G = "tests/ground_truth/datasets"
_EX = f"{_U}/strategies/example"
_S = f"{_U}/service"
_E = "tests/e2e"
_Q = "tests/quality"

_V05_003_EVIDENCE: dict[str, tuple[str, ...]] = {
    "AC-5301": _nodes(
        f"{_S}/test_strategy_cli.py",
        "test_template_names_cover_the_six_templates",
        "test_every_template_renders_valid_python",
    ),
    "AC-5302": _nodes(
        f"{_S}/test_strategy_cli.py",
        "test_list_reports_every_strategy_as_unverified",
        "test_list_reports_the_interval_of_each_lightgbm_strategy",
    ),
    "AC-5303": _nodes(
        f"{_EX}/test_lightgbm_30m.py",
        "test_decides_once_per_closed_slot_and_never_on_a_forming_bar",
        "test_session_bar_clock_counts_eight_bars_per_session",
    ),
    "AC-5304": _nodes(f"{_EX}/test_lightgbm_30m.py", "test_top_k_limits_the_target_set"),
    "AC-5305": _nodes(
        f"{_G}/test_intraday_labels.py",
        "test_first_signal_uses_next_bar_open_and_next_day_first_open",
        "test_last_slot_enters_next_trading_day_first_bar",
    )
    + _nodes(f"{_EX}/test_lightgbm_30m.py", "test_labels_come_from_the_t_plus_one_contract"),
    "AC-5306": _nodes(
        f"{_G}/test_intraday_labels.py",
        "test_label_is_null_when_exit_bar_open_is_missing",
        "test_intraday_round_trip_is_not_the_label",
    ),
    "AC-5307": _nodes(
        f"{_D}/test_minute_daily_consistency.py",
        "test_explicit_suspension_mismatch_warns_and_real_sample_is_clean",
        "test_open_and_close_half_tick_tolerance_and_label_hint",
        "test_high_and_low_inclusion_flags_out_of_bounds_only",
        "test_volume_relative_tolerance_and_shares_unit_hint",
        "test_wind_tunnel_runs_l3_minute_daily_consistency_as_non_blocking_warn",
        "test_wizard_minute30_sync_runs_and_persists_consistency_report",
        "test_cli_enable_returns_and_persists_consistency_report",
        "test_web_enable_displays_consistency_report_on_datasource_page",
        "test_ai_enable_provider_tool_returns_consistency_report",
        "test_strategy_report_renders_nonblocking_yellow_badge_for_30m_warn",
    ),
    "AC-5308": _nodes(
        f"{_G}/test_intraday_labels.py",
        "test_availability_blocks_same_day_lot",
        "test_availability_allows_next_day_lot",
    )
    + _nodes(f"{_S}/test_strategy_engine.py", "test_replay_accepts_a_next_day_sell"),
    "AC-5309": _nodes(
        f"{_S}/test_strategy_engine_tunnel.py",
        "test_overselling_at_fill_time_fails_the_account_check",
    ),
    "AC-5310": _nodes(
        f"{_S}/test_backtest_broker.py",
        "test_buy_minute_rejects_when_fully_locked_at_up_limit",
        "test_sell_minute_rejects_when_fully_locked_at_down_limit",
        "test_buy_minute_missing_up_limit_rejected",
        "test_sell_minute_missing_down_limit_rejected",
    )
    + _nodes(f"{_S}/test_strategy_engine.py", "test_reduce_orders_keeps_unfilled_intents"),
    "AC-5311": _nodes(
        f"{_S}/test_strategy_engine.py",
        "test_perturbation_only_touches_bars_after_the_cutoff",
        "test_the_last_slot_daily_bar_is_invisible_by_default",
        "test_the_last_slot_daily_bar_stays_invisible_even_with_cheat_on_close",
    )
    + _nodes(f"{_G}/test_minute_factors.py", "test_alignment_never_leaks_the_same_day_value"),
    "AC-5312": _nodes(
        f"{_G}/test_intraday_labels.py",
        "test_purge_keeps_only_matured_exits",
        "test_purge_compares_an_aware_decision_time_on_the_exchange_clock",
    ),
    "AC-5313": _nodes(
        f"{_EX}/test_lightgbm_1d.py",
        "test_required_datasets_match_the_columns_the_strategy_reads",
    )
    + _nodes(
        f"{_D}/test_readiness.py",
        "test_require_strategy_ready_fails_a_missing_dataset_with_a_remedy",
        "test_require_strategy_ready_passes_a_fully_covered_strategy",
    ),
    "AC-5314": _nodes(
        f"{_EX}/test_lightgbm_1m.py",
        "test_identity_matches_the_contract",
        "test_rebalance_sells_holdings_outside_targets",
        "test_rebalance_buys_new_targets",
    )
    + _nodes(
        f"{_G}/test_monthly_rank.py",
        "test_forming_month_never_contributes_a_label",
        "test_purge_excludes_unmatured_exit_months",
        "test_month_end_features_use_closed_bars_only",
    ),
    "AC-5315": _nodes(
        f"{_G}/test_minute_factors.py",
        "test_daily_factors_align_from_the_next_session_only",
    )
    + _nodes(
        f"{_S}/test_strategy_gate.py",
        "test_feature_intervals_records_each_factors_source_interval",
        "test_feature_intervals_is_empty_for_no_factors",
    ),
    "AC-5316": _nodes(
        f"{_S}/test_strategy_wind_tunnel.py",
        "test_zero_trade_smoke_is_inconclusive",
    )
    + _nodes(
        f"{_S}/test_strategy_engine_tunnel.py",
        "test_every_builtin_ml_strategy_passes_the_real_tunnel",
    )
    + _nodes(
        f"{_S}/test_strategy_origin.py",
        "test_exact_shipped_class_is_builtin",
        "test_subclass_is_user_even_with_the_same_name",
    ),
    "AC-5317": _nodes(
        f"{_S}/test_strategy_wind_tunnel.py",
        "test_badge_is_stale_when_fingerprint_moves",
    )
    + _nodes(f"{_S}/test_strategy_gate.py", "test_editing_one_bar_turns_the_pass_stale")
    + _nodes(
        f"{_S}/test_strategy_qualification.py",
        "test_editing_external_factor_source_makes_qualification_stale",
        "test_ordinary_run_parameters_do_not_move_qualification",
    ),
    "AC-5318": _nodes(
        f"{_S}/test_strategy_wind_tunnel.py",
        "test_simulation_gate_blocks_every_non_pass",
    )
    + _nodes(
        f"{_S}/test_strategy_gate.py",
        "test_deploy_to_paper_uses_structural_qualification_not_run_pass",
    )
    + _nodes(
        f"{_S}/test_strategy_qualification_wiring.py",
        "test_require_implementation_qualified_blocks_fail",
        "test_paper_gate_blocks_unqualified_implementation",
    )
    + _nodes(
        f"{_S}/test_deploy_restart_contract.py",
        "test_official_builtin_with_no_any_report_deploys",
        "test_restart_passes_on_structural_identity_without_any_report",
        "test_same_daily_close_config_is_accepted_by_both_deploy_and_restart",
        "test_legal_config_passes_both_deploy_and_restart",
        "test_restart_refuses_bad_or_empty_snapshot_identity",
    ),
    "AC-5319": _nodes(
        f"{_S}/test_ai_strategy_tools.py",
        "test_tool_set_is_exactly_the_three_strategy_tools",
        "test_no_shell_path_or_url_tool_is_exposed",
        "test_wind_tunnel_runs_the_real_engine_for_a_workshop_strategy",
    )
    + _nodes(
        f"{_E}/test_v05_provider_workshop.py",
        "test_web_strategy_studio_closed_loop_with_mock_model",
    ),
    "AC-5320": _nodes(f"{_S}/test_strategy_cli.py", "test_check_output_is_strict_json"),
    "AC-5321": _nodes(
        f"{_Q}/test_v05_edition_boundary.py",
        "CeBoundaryTest::test_official_ce_surface_does_not_bundle_pro_only_controls",
        "ScopeControlTest::test_no_openapi_range_cli_was_added",
    )
    + _nodes(
        f"{_Q}/test_v05_release_surface.py",
        "ReleaseSurfaceTest::test_index_mirrors_readme_without_badges_or_doc_prefixed_links",
    ),
    "AC-5322": _nodes(
        f"{_S}/test_strategy_timing_budget.py",
        "test_single_slot_p95_is_inside_the_budget",
    ),
    "AC-5323": _nodes(
        f"{_G}/test_minute_factors.py",
        "test_open_return_is_measured_from_the_first_bar_of_the_session",
        "test_vwap_deviation_uses_the_session_cumulative_vwap",
        "test_volume_ratio_is_null_until_the_window_is_full",
        "test_realized_vol_is_the_session_sample_std_of_log_returns",
        "test_limit_distance_is_null_when_the_limit_price_is_unknown",
        "test_every_factor_is_grouped_by_asset",
        "test_features_expose_every_contract_id",
        "test_daily_factors_align_from_the_next_session_only",
        "test_alignment_never_leaks_the_same_day_value",
    ),
    "AC-5324": _nodes(
        f"{_EX}/test_lightgbm_30m.py",
        "test_contract_declares_30m_and_the_full_dataset_set",
    )
    + _nodes(f"{_EX}/test_lightgbm_1m.py", "test_required_datasets_are_declared"),
    "AC-5325": _nodes(
        f"{_S}/test_v05_factor_presets.py",
        "test_preset_records_source_intervals_and_binds_them_in_the_hash",
        "test_a_thirty_minute_preset_may_mix_daily_factors",
    ),
    "AC-5326": _nodes(
        f"{_S}/test_strategy_parity.py",
        "test_each_ml_strategy_has_shadow_run_evidence",
    )
    + _nodes(
        f"{_S}/test_shadow_30m_ml.py", "test_restart_continues_without_re_filling_or_skipping"
    ),
    "AC-5327": _nodes(
        f"{_S}/test_strategy_parity.py",
        "test_the_three_ml_strategies_fill_identically_in_backtest_and_paper",
    ),
}

__all__ = ["_V05_003_EVIDENCE"]
