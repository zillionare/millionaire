# AC-6004 SHAP slice — reproducible TreeSHAP for the actual 30m model

Date: 2026-12-03 · branch `codex/v06-002-factor-plugins` · worktree
`millionaire-v06-002-factors`. All changes are uncommitted; no stage/commit/merge/push/tag/
release/deploy and no real account, market or service was touched.

## Rework scope (this round)

Two binding/identity defects were raised by independent review and are fixed here.

1. **Source provenance was guessed from name suffixes.** `MinuteRankModel.fit` derived a
   column's source interval by checking an `_d1` suffix, so a discoverable 30m plugin named
   `ai_native_d1` was mislabeled `1d`, and a real daily factor's raw ID was reported as its
   aligned panel column (`bias_5_d1`) instead of `bias_5`. Aligned-name collisions were not
   detected.
2. **The narrow interface trusted unverifiable input.** A frozen frame with no `date` column
   was accepted and the requested slot copied into the payload, and a duplicated asset was
   silently mapped to its first row.

Both are fixed without changing the report/UI/CLI wiring or enabling the strict Web entry.

## Fix 1 — metadata-driven column binding

New `FeatureBinding(factor_id, source_interval, input_column, model_column, cross_interval)`
in `_ml_intraday.py`.

* `bind_feature_columns(minute_features, daily_features)` takes the strategy's **resolved**
  split (`_split_feature_ids` → `factor_intervals_map`) and binds, in fit order:
  - raw factor ID (e.g. `bias_5`, `ai_native_d1`);
  - declared source interval from factor metadata (plugin `bar_interval` / built-in 30m);
  - panel input column (`bias_5_d1` for a real daily factor, `ai_native_d1` for the 30m plugin);
  - model column (`*_z`).
  It rejects a factor whose declared interval contradicts its list, a duplicate factor, and
  an **aligned-name collision** (`ai_native` daily → `ai_native_d1_z` collides with the 30m
  `ai_native_d1` plugin) before any training.
* `resolve_feature_bindings(columns)` is the metadata-driven fallback for direct model
  construction: a column that is itself a declared factor wins over an `_d1` suffix reading,
  so `ai_native_d1` stays 30m; unknown/ambiguous columns are rejected rather than guessed.
* `MinuteRankModel` now stores `bindings`; `raw_feature_ids` / `feature_sources` are derived
  from them. `provenance()` adds `feature_bindings`. `training_rows` accepts explicit
  `cross_interval_columns`, and the strategy passes its bound cross-interval inputs, so the
  null-row filter no longer depends on the suffix either.
* `LightGBM30mStrategy` builds `self._bindings` from the resolved split and trains with
  `MinuteRankModel(bindings=...)`.

## Fix 2 — verify slot and asset identity

`_verify_slot_input` now refuses (raises `ExplanationUnavailable`) when:

* the frozen input has no `date` column (reason `slot_mismatch`) — it never copies the
  requested slot into the payload;
* the `date` set is not exactly the declared slot (`slot_mismatch`);
* there is no `asset` column (`slot_mismatch`);
* the requested asset is absent (`asset_not_in_slot`) or appears more than once
  (`duplicate_asset`) — it is never mapped to the first row.

Column **order** remains irrelevant because selection is by bound name, so a safe reordering
still explains identically.

## Verification (real LightGBM)

`tests/unit/quantide/strategies/example/test_ac6004_30m_treeshap.py` (17) now also covers:

* `ai_native_d1` (discoverable 30m plugin) binds `30m` / input `ai_native_d1`; a real daily
  `bias_5` binds `1d` / input `bias_5_d1` / raw ID `bias_5` — in a real fitted strategy model.
* `resolve_feature_bindings(("ai_native_d1", "bias_5_d1"))` returns the same metadata split.
* Aligned collision `bind_feature_columns(("ai_native_d1",), ("ai_native",))` and the same
  via a strategy config are rejected with `列名冲突` before training.
* Missing `date` → `slot_mismatch`; duplicate asset → `duplicate_asset`; healthy reordered
  input still explains with identical named contributions.
* Retained: repeat ≤ 1e-12, raw additivity ≤ 1e-9, normalized additivity ≤ 1e-9, constant
  column = 0, single-signal dominance, column-drift/untrained/wrong-slot/wrong-asset refusal,
  same-day two-slot distinction, and no retrain during explanation.

## Real run evidence (out of repo)

* `/private/tmp/millionaire/64ee9db29116/ac6004-shap-binding-rework/run_binding_check.py`
  (`binding-check.txt`, `binding-check.json`) reproduces both counterexamples:
  `ai_native_d1` → 30m, `bias_5` raw ID preserved, collision rejected, repeat `0.0`,
  raw additivity `5.5e-18`, missing-date and duplicate-asset rejected, reordered accepted.
* `/private/tmp/millionaire/64ee9db29116/ac6004-shap-slice/run_shap_slice.py` still runs the
  real `BacktestRunner` on the isolated fixed market and explains two same-day slots:
  repeat `0.0`, raw additivity `2.08e-17`, normalized `2.22e-15`, `model_ref=""`.

## Checks run

* New/updated slice test — 17 passed.
* Targeted regression (slice, 30m strategy, strategy gate, AC-6004 strict, attribution,
  Web presets, minute/monthly snapshots, 30m coverage, factor presets, D-39, 1m features,
  plugin discovery) — 98 + 68 + 34 passed in batches.
* `ruff check` pass; `mypy quantide` 485 files pass; `scripts.check_quality` (lint/line-width,
  cognitive complexity, duplication/size, Web payload) pass.
* `scripts.artifact_paths --check-layout` pass; no checkout pollution, no staging.

## Still not connected

The report path (`_shap_predictions`, `attribution_payload`, `ablation_strict` collection)
still has no slot parameter and 30m reports `decision_slot_only` with no numbers. No 1M,
live/COC, cross-tree, model persistence, Web/UI/CLI change, or strict Web opening.

## Original slice (still current)

The first delivery remains valid: `MinuteRankModel.fit` binds real factor names into the
booster, `explain_slot` computes TreeSHAP from the actual booster and the exact frozen slot
input, and `LightGBM30mStrategy` keeps a bounded in-memory `DecisionExplanationContext`
(model instance + frozen frame). No per-decision model is persisted, and the report path
still has no slot parameter, so 30m reports `decision_slot_only` with no numbers and an
empty `model_ref`.

Remaining wiring for the next slice: pass `strategy_signals.slot` through the attribution
service, collect captured slot payloads from the strict run, and feed the existing
attribution/ablation views — without adding a Web page. No 1M, live/COC, cross-tree, model
persistence, or strict Web opening.
