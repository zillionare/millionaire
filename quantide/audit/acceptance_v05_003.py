"""Exact v0.5-003 acceptance evidence declarations (D-45).

One representative node set per AC-5301..AC-5327.  Withdrawn or deferred ACs
(AC-5325 ablation/SHAP, AC-5323 wind-tunnel path) are bound to the evidence that
actually covers their v0.5 scope; the deferral is recorded in the spec and the
release notes, not hidden by a missing binding.
"""

from __future__ import annotations


def _nodes(path: str, *names: str) -> tuple[str, ...]:
    return tuple(f"{path}::{name}" for name in names) if names else (path,)


_U = "tests/unit/quantide"
_G = "tests/ground_truth/datasets"
_EX = f"{_U}/strategies/example"
_S = f"{_U}/service"
_E = "tests/e2e"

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
    ),
    "AC-5304": _nodes(f"{_EX}/test_lightgbm_30m.py", "test_top_k_limits_the_target_set"),
    "AC-5305": _nodes(f"{_G}/test_intraday_labels.py")
    + _nodes(f"{_EX}/test_lightgbm_30m.py", "test_labels_come_from_the_t_plus_one_contract"),
    "AC-5306": _nodes(
        f"{_G}/test_intraday_labels.py",
        "test_label_is_null_when_exit_bar_open_is_missing",
        "test_intraday_round_trip_is_not_the_label",
    ),
    "AC-5307": _nodes(f"{_G}/test_schema_oracles.py")
    + _nodes(f"{_U}/data/datasets/test_builtin.py"),
    "AC-5308": _nodes(f"{_G}/test_intraday_labels.py")
    + _nodes(f"{_S}/test_strategy_engine.py", "test_replay_accepts_a_next_day_sell"),
    "AC-5309": _nodes(
        f"{_S}/test_strategy_engine_tunnel.py",
        "test_overselling_at_fill_time_fails_the_account_check",
    ),
    "AC-5310": _nodes(f"{_U}/service/test_backtest_broker.py")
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
    + _nodes(f"{_U}/data/datasets/test_readiness.py"),
    "AC-5314": _nodes(f"{_EX}/test_lightgbm_1m.py") + _nodes(f"{_G}/test_monthly_rank.py"),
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
    ),
    "AC-5317": _nodes(
        f"{_S}/test_strategy_wind_tunnel.py",
        "test_badge_is_stale_when_fingerprint_moves",
    )
    + _nodes(f"{_S}/test_strategy_gate.py", "test_editing_one_bar_turns_the_pass_stale"),
    "AC-5318": _nodes(
        f"{_S}/test_strategy_wind_tunnel.py",
        "test_simulation_gate_blocks_every_non_pass",
    )
    + _nodes(
        f"{_S}/test_strategy_gate.py", "test_deploy_to_paper_is_blocked_without_a_current_pass"
    ),
    "AC-5319": _nodes(f"{_S}/test_ai_strategy_tools.py")
    + _nodes(f"{_E}/test_v05_provider_workshop.py"),
    "AC-5320": _nodes(f"{_S}/test_strategy_cli.py", "test_check_output_is_strict_json"),
    "AC-5321": _nodes("tests/quality/test_v05_edition_boundary.py"),
    "AC-5322": _nodes(
        f"{_S}/test_strategy_timing_budget.py",
        "test_single_slot_p95_is_inside_the_budget",
    ),
    "AC-5323": _nodes(f"{_G}/test_minute_factors.py"),
    "AC-5324": _nodes(
        f"{_EX}/test_lightgbm_30m.py",
        "test_contract_declares_30m_and_the_full_dataset_set",
    )
    + _nodes(f"{_EX}/test_lightgbm_1m.py", "test_required_datasets_are_declared"),
    "AC-5325": _nodes(
        f"{_S}/test_v05_factor_presets.py",
        "test_preset_records_source_intervals_and_binds_them_in_the_hash",
    )
    + _nodes(
        f"{_S}/test_v05_factor_presets.py", "test_a_thirty_minute_preset_may_mix_daily_factors"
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
