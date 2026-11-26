"""Exact v0.5-002 acceptance evidence declarations (D-45).

One representative node set per AC-5201..AC-5228.  Bindings are file::test
selectors resolved against the same checkout's collection, so a renamed or
deleted test is a hard error rather than a silent gap.
"""

from __future__ import annotations


def _nodes(path: str, *names: str) -> tuple[str, ...]:
    return tuple(f"{path}::{name}" for name in names) if names else (path,)


_U = "tests/unit/quantide"
_D = f"{_U}/data/datasets"
_S = f"{_U}/service"
_E = "tests/e2e"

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
    + _nodes(f"{_D}/test_store.py"),
    "AC-5204": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_volume_in_shares_is_fail",
        "test_price_rounding_is_fail_with_hint",
    )
    + _nodes(
        f"{_D}/test_compare.py",
        "test_amount_hint_mentions_kilo_yuan_when_reported_in_ten_thousands",
    ),
    "AC-5205": _nodes(f"{_D}/test_ports.py", "test_capability_covers_reports_membership"),
    "AC-5206": _nodes(
        f"{_D}/test_wind_tunnel.py",
        "test_calendar_uses_its_own_lower_floor",
    )
    + _nodes(f"{_D}/test_ports.py", "test_exchange_code_is_normalised"),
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
    + _nodes(f"{_D}/test_provider_currentness.py"),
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
    )
    + _nodes(
        f"{_D}/test_provider_cli.py",
        "test_check_rejects_a_provider_that_reads_the_sample_path",
        "test_cli_check_accepts_a_provider_file_path_without_parent_import",
    )
    + _nodes(f"{_E}/web/test_provider_web_isolation.py"),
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
    + _nodes(f"{_D}/test_sample_case_coverage.py"),
    "AC-5216": _nodes(
        f"{_D}/test_provider_cli.py",
        "test_json_output_has_no_nan",
        "test_enable_rejects_interval_mismatch",
        "test_provider_enable_unknown_is_rejected",
        "test_child_errors_are_rebuilt_as_their_classified_types",
    ),
    "AC-5217": _nodes(f"{_S}/test_ai_provider_tools.py")
    + _nodes(f"{_E}/test_v05_provider_workshop.py"),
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
    "AC-5220": _nodes(f"{_D}/test_store.py")
    + _nodes(f"{_D}/test_builtin.py", "test_baostock_declares_only_30m_and_no_limit"),
    "AC-5221": _nodes(f"{_D}/test_readiness.py") + _nodes(f"{_S}/test_run_readiness.py"),
    "AC-5222": _nodes(f"{_U}/web/test_provider_panel.py")
    + _nodes(f"{_E}/web/test_provider_web_isolation.py"),
    "AC-5223": _nodes("tests/quality/test_v05_edition_boundary.py"),
    "AC-5225": _nodes(
        f"{_D}/test_builtin.py",
        "test_builtin_tushare_bars_passes_the_full_wind_tunnel",
    )
    + _nodes(f"{_D}/test_sample_case_coverage.py"),
    "AC-5226": _nodes(f"{_D}/test_provider_cli.py", "test_unit_error_is_fail_with_exit_three")
    + _nodes(
        f"{_D}/test_provider_cli.py", "test_child_errors_are_rebuilt_as_their_classified_types"
    ),
    "AC-5227": _nodes(
        f"{_D}/test_provider_cli.py", "test_cli_sync_imports_reads_and_writes_in_a_child"
    )
    + _nodes(f"{_D}/test_provider_sync.py"),
    "AC-5228": _nodes("tests/quality/test_v05_release_surface.py"),
}

__all__ = ["_V05_002_EVIDENCE"]
