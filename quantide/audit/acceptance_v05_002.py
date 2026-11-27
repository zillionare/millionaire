"""Exact v0.5-002 acceptance evidence declarations (D-45).

One representative node set per AC-5201..AC-5228.  Bindings are file::test
selectors resolved against the same checkout's collection, so a renamed or
deleted test is a hard error rather than a silent gap.
"""

from __future__ import annotations


def _nodes(path: str, *names: str) -> tuple[str, ...]:
    return tuple(f"{path}::{name}" for name in names)


_U = "tests/unit/quantide"
_D = f"{_U}/data/datasets"
_G = "tests/ground_truth/datasets"
_S = f"{_U}/service"
_E = "tests/e2e"
_Q = "tests/quality"

_V05_002_EVIDENCE: dict[str, tuple[str, ...]] = {
    "AC-5201": _nodes(
        f"{_D}/test_ports.py",
        "test_undeclared_dataset_is_not_supported",
        "test_undeclared_market_is_not_supported",
        "test_none_result_becomes_typed_empty_frame",
    ),
    "AC-5202": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_missing_core_datasets_reports_gaps",
    )
    + _nodes(f"{_D}/test_registry.py", "test_different_markets_are_independent"),
    "AC-5203": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_matching_provider_is_pass",
    )
    + _nodes(
        f"{_D}/test_store.py",
        "test_merge_daily_unpublished_yields_to_aux",
        "test_merge_daily_no_permission_is_never_overwritten",
        "test_limit_price_projection_uses_limit_status",
    ),
    "AC-5204": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_volume_in_shares_is_fail",
        "test_price_rounding_is_fail_with_hint",
    )
    + _nodes(
        f"{_D}/test_compare.py",
        "test_amount_hint_mentions_kilo_yuan_when_reported_in_ten_thousands",
    ),
    "AC-5205": _nodes(f"{_D}/test_ports.py", "test_capability_covers_reports_membership")
    + _nodes(
        f"{_G}/test_schema_oracles.py",
        "test_securities_on_matches_hand_calculated_interval",
        "test_security_list_schema_accepts_hand_built_frame",
    ),
    "AC-5206": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_calendar_uses_its_own_lower_floor",
    )
    + _nodes(f"{_D}/test_ports.py", "test_exchange_code_is_normalised")
    + _nodes(f"{_G}/test_schema_oracles.py", "test_minute_slots_match_eight_closed_bars"),
    "AC-5207": _nodes(
        f"{_D}/test_provider_cli.py",
        "test_discovery_skips_broken_files",
        "test_discovery_reports_an_invalid_provider_id",
        "test_discovery_reports_a_duplicate_provider_id",
        "test_source_checkout_provider_dir_is_rejected",
    ),
    "AC-5208": _nodes(
        f"{_D}/test_provider_cli.py",
        "test_register_refuses_non_pass",
    )
    + _nodes(
        f"{_D}/test_provider_currentness.py",
        "test_current_pass_enables_and_lists_pass",
        "test_same_version_sample_digest_change_blocks_enable",
        "test_checker_version_change_blocks_enable",
        "test_declared_capability_change_marks_listing_stale_and_blocks_enable",
    ),
    "AC-5209": _nodes(
        f"{_D}/test_registry.py",
        "test_enable_key_is_single_market",
        "test_replacing_a_provider_writes_history",
        "test_different_markets_are_independent",
    ),
    "AC-5210": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_insufficient_coverage_is_inconclusive",
        "test_missing_required_case_is_inconclusive",
        "test_calendar_uses_its_own_lower_floor",
    ),
    "AC-5211": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_price_rounding_is_fail_with_hint",
        "test_volume_in_shares_is_fail",
        "test_missing_limit_filled_with_zero_is_fail_on_l1",
        "test_backfilling_history_with_the_current_st_snapshot_is_fail",
    ),
    "AC-5212": _nodes(f"{_D}/test_compare.py", "test_adjust_is_compared_by_sign_only"),
    "AC-5213": _nodes(
        f"{_D}/test_static_scan.py",
        "test_sample_path_literal_is_rejected",
        "test_an_oversized_literal_collection_is_rejected",
        "test_answer_key_imports_are_rejected",
        "test_allowlist_and_bypass_vectors_are_rejected",
    )
    + _nodes(
        f"{_D}/test_provider_cli.py",
        "test_check_rejects_a_provider_that_reads_the_sample_path",
        "test_cli_check_accepts_a_provider_file_path_without_parent_import",
    )
    + _nodes(
        f"{_E}/web/test_provider_web_isolation.py",
        "test_isolated_check_does_not_import_in_the_parent",
    ),
    "AC-5214": _nodes(
        f"{_D}/test_samples.py",
        "test_install_is_idempotent",
        "test_failed_install_leaves_no_staging",
        "test_tampered_file_fails_verification",
    ),
    "AC-5215": _nodes(
        f"{_D}/test_samples.py",
        "test_recent_cases_cover_the_required_set",
        "test_history_cases_cover_the_required_set",
        "test_every_file_is_within_the_size_budget",
    )
    + _nodes(
        f"{_D}/test_sample_case_coverage.py",
        "test_every_required_bars_case_exists_for_every_market",
        "test_beijing_suspension_is_the_only_uncovered_bars_cell",
    ),
    "AC-5216": _nodes(
        f"{_D}/test_provider_cli.py",
        "test_json_output_has_no_nan",
        "test_enable_rejects_interval_mismatch",
        "test_provider_enable_unknown_is_rejected",
        "test_child_errors_are_rebuilt_as_their_classified_types",
    ),
    "AC-5217": _nodes(
        f"{_S}/test_ai_provider_tools.py",
        "test_tool_set_is_exactly_the_five_provider_tools",
        "test_no_shell_path_or_url_tool_is_exposed",
        "test_wind_tunnel_passes_a_correct_provider",
        "test_tools_never_place_a_token_in_the_result",
    )
    + _nodes(
        f"{_E}/test_v05_provider_workshop.py",
        "test_web_provider_studio_closed_loop_with_mock_model",
    ),
    "AC-5218": _nodes(
        f"{_S}/test_minute30_plan.py",
        "test_all_shsz_is_a_background_job_that_names_beijing",
        "test_example_pool_downloads_only_the_fixed_pool_for_one_year",
        "test_none_downloads_nothing",
    ),
    "AC-5219": _nodes(
        f"{_E}/test_v05_provider_workshop.py",
        "test_skill_closed_loop_init_check_fix_register_sync",
    ),
    "AC-5220": _nodes(
        f"{_D}/test_store.py",
        "test_write_aux_partitions_by_year_and_month",
        "test_merge_daily_ok_wins",
        "test_merge_daily_unpublished_yields_to_aux",
    )
    + _nodes(f"{_D}/test_builtin.py", "test_baostock_declares_only_30m_and_no_limit"),
    "AC-5221": _nodes(
        f"{_D}/test_readiness.py",
        "test_require_ready_raises_listing_every_gap",
        "test_require_strategy_ready_fails_a_missing_dataset_with_a_remedy",
        "test_require_strategy_ready_reports_the_market_that_has_no_source",
    )
    + _nodes(
        f"{_S}/test_run_readiness.py",
        "test_require_run_ready_rejects_sh_only_store_for_sz",
        "test_require_run_ready_passes_covered_scope",
    ),
    "AC-5222": _nodes(
        f"{_U}/web/test_provider_panel.py",
        "test_panel_marks_the_enabled_owner",
        "test_enable_from_form_writes_the_shared_registry",
        "test_enable_from_form_refuses_a_stale_pass",
        "test_panel_never_renders_a_token",
    )
    + _nodes(
        f"{_E}/web/test_provider_web_isolation.py",
        "test_enable_and_replace_share_the_cli_registry",
    ),
    "AC-5223": _nodes(
        f"{_Q}/test_v05_edition_boundary.py",
        "CeBoundaryTest::test_daily_basic_fetch_keeps_official_capability_columns_only",
        "ScopeControlTest::test_no_alert_linkage_or_range_ui_modules_were_added",
        "OpenExtensionTest::test_custom_risk_extension_loads_from_user_directory",
    ),
    "AC-5224": (),
    "AC-5225": _nodes(
        f"{_D}/test_builtin.py",
        "test_builtin_tushare_bars_passes_the_full_wind_tunnel",
        "test_baostock_declares_only_30m_and_no_limit",
    )
    + _nodes(
        f"{_D}/test_sample_case_coverage.py",
        "test_a_correct_shanghai_shenzhen_provider_now_passes",
        "test_the_beijing_verdict_is_unchanged",
    ),
    "AC-5226": _nodes(
        f"{_D}/test_provider_cli.py",
        "test_unit_error_is_fail_with_exit_three",
        "test_child_errors_are_rebuilt_as_their_classified_types",
    ),
    "AC-5227": _nodes(
        f"{_D}/test_provider_cli.py",
        "test_cli_sync_imports_reads_and_writes_in_a_child",
    )
    + _nodes(
        f"{_D}/test_provider_sync.py",
        "test_non_pass_provider_is_refused",
        "test_unenabled_market_is_refused_not_written",
        "test_calendar_window_filters_returned_rows_without_changing_the_snapshot",
    ),
    "AC-5228": _nodes(
        f"{_Q}/test_v05_release_surface.py",
        "ReleaseSurfaceTest::test_native_install_checks_and_unsigned_release_steps_are_first",
        "ReleaseSurfaceTest::test_outdated_v05_status_phrases_are_absent",
        "ReleaseSurfaceTest::test_readme_and_index_share_the_four_pillar_story",
        "ReleaseSurfaceTest::test_removed_demo_bundle_is_not_advertised",
    ),
}

__all__ = ["_V05_002_EVIDENCE"]
