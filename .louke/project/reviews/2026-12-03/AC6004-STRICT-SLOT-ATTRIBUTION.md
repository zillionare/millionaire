# AC-6004 slice 2 — actual-slot TreeSHAP into the strict ablation report

Date: 2026-12-03 · branch `codex/v06-002-factor-plugins` · worktree
`millionaire-v06-002-factors`. All changes are uncommitted; no stage/commit/merge/push/tag/
release/deploy, no Web page opened and no real profile/account/market/service touched.

## Goal

The strict CLI source-interval ablation already runs baseline and variant on one signed
snapshot. This slice attaches **each run's own decision-time TreeSHAP** to the existing
report, keyed by the explicit signal slot and asset, without guessing from trade dates and
without persisting per-decision models.

## Production chain

1. `LightGBM30mStrategy.on_bar` scores the frozen slot frame, then calls the internal
   `quantide.service.decision_attribution.capture_decision(...)` with **that** model
   instance, **that** frame and the selected targets. With no sink installed (normal
   backtest) this is a no-op. The collector is independent of the 32-slot interactive
   `EXPLANATION_SLOT_LIMIT`, so a long run is not silently reduced to its last 32 slots.
2. `collect_decision_attribution()` installs a bounded, process-local/context-scoped sink
   only around `_execute_backtest` in the strict runner. Both baseline and variant runs get
   their own sink.
3. The sink records `slot`, `asset`, `rank`, `score`, `raw_prediction`, `raw_baseline`,
   `raw_contributions`, per-factor contributions/sources and the model provenance
   (`model_digest`, `feature_bindings`, `model_ref=""`).
4. `ablation_contract.attribution_payload(...)` now accepts both runs' captures and builds
   the report block; `ablation_strict` stores each run's capture under
   `baseline.decision_attribution` / `variants[0].decision_attribution` and the aggregate
   under `report["attribution"]`.
5. `research_cli.backtest_run_payload` → CLI envelope returns the same report, so
   `millionaire backtest run --ablation-vs ... --remove-source-interval 1d` outputs the
   actual contributions/predictions.

## Fail-closed rules (`attribution_contract._slot_attribution_reason`)

A run's captures are `available` only when every record:

* carries an explicit non-empty `slot` and `asset` (never reconstructed from a fill date);
* is `explanation_kind="treeshap"`, `model_origin="run_model"`, has a model digest and an
  empty `model_ref` (nothing persisted/fabricated);
* has model `feature_bindings` exactly equal to the run's declared factor set, with each
  factor's declared source interval matching the split;
* has per-feature rows covering exactly that set, with **no removed factor** in either the
  bindings or the contributions (baseline may show removed factors; variant may not);
* has `raw_baseline + sum(raw_contributions) == raw_prediction` within `1e-9`.

Additional guards in the collector:

* any failed/missing explanation makes the run `unavailable` (never a zero-filled record);
* a change of feature binding inside one run is `unavailable` (mixed models);
* only the explicit record cap (default 2048 records) yields `partial`, and coverage reports
  `record_limit`, attempted/captured/dropped/failed counts, slots and first/last slot;
* status/coverage/`model.{digests,feature_bindings}` are reported per run, and
  `decisions` keeps each slot/asset group separately, so same-day slots stay independent.

Legacy behaviour without slot captures is unchanged: the 30m date-based path still reports
`decision_slot_only` with no numbers, and the strict **Web** entry remains refused.

## Tests

New fast contract tests `tests/unit/quantide/service/test_ac6004_decision_attribution.py`
(16) cover the collector cap, failed/missing capture, binding change, removed-factor leak,
interval/binding mismatch, non-additivity, explicit slot/asset and the unchanged legacy
`decision_slot_only` path.

The real fixed cross-period `next_open` test
(`test_ac6004_source_interval_ablation.py::test_strict_ablation_removes_only_daily_factors_and_replays_one_snapshot`,
18 in the file) now asserts on the actual report:

* both runs captured 64 slots × 3 targets = 192 records (well past 32), zero failures,
  no truncation, `record_limit=2048`;
* baseline covers all 30m+1d factors, variant covers only the 30m factors, and the removed
  factors never appear in the variant's bindings or contributions;
* every record's contributions add back to its prediction; per-record model digest is in
  the run's digest list and `model_ref=""`;
* same-day 10:00 / 15:00 records have distinct slots and predictions;
* a second complete double-run reproduces `experiment_id`, snapshot, slots/assets and every
  prediction/contribution (`max|delta| ≤ 1e-12`);
* the CLI envelope serializes the report with the numbers intact.

Retained regressions: snapshot pin/identity contract, legacy preset-vs-preset ablation and
the Web strict-admission refusal.

## Real evidence (out of repo)

`/private/tmp/millionaire/64ee9db29116/ac6004-strict-slice/`

* `run_strict_slice.py`; `strict-report.json`, `strict-report-envelope.json`, `strict-slice.txt`
* status `available`; baseline 64 slots / 192 records, max additivity `1.041e-17`; variant
  64 / 192, `1.214e-17`; rerun `0.000e+00` for both; 8 same-day slots kept separate;
  snapshot `local-30m:e5e70cc5…`; `experiment_id bf9a1185…` stable.

## Checks run

* New contract tests 16 passed; strict ablation file 18 passed; combined 34 passed.
* Targeted regressions (30m TreeSHAP slice, 30m strategy, research CLI, strategy gate,
  attribution, Web presets, minute/monthly snapshots, 30m coverage, factor presets, D-39,
  1m features, plugin discovery) passed in batches.
* `ruff` pass; `mypy quantide` 486 files pass; `scripts.check_quality` all gates pass.

## Not in scope

No Web page/route opened, no per-decision model persistence, no 1M/live/COC/cross-tree
model change, and no change to the report's date-based attribution path. `decision_attribution`
records are bounded and in-memory for the duration of one strict run.

## Rework — report-boundary evidence must be complete and non-swappable

Independent review produced three deterministic counterexamples at the report
entry: deleting `raw_prediction`/`raw_baseline`/`raw_contributions` from a
healthy variant record, setting `raw_prediction=NaN`, or swapping
`raw_contribution`/`total` between two factor rows were all accepted as
`available`; the swap also reattributed the metric. The root causes were
zero-filling missing numbers, comparing NaN with `>`, checking only the sum and
factor set, and aggregating unvalidated `features[].total`.

### What changed

* `ablation_contract._finite_number` now accepts only real finite `int|float`
  values — `None`, `bool`, strings, `NaN` and `±inf` are refused.
* `_record_numeric_reason` requires finite `raw_prediction`, `raw_baseline` and a
  `raw_contributions` vector whose length equals the model bindings; additivity
  is checked on those numbers (missing no longer becomes `0.0`).
* `_record_feature_reason` requires the factor rows to be in model-column order
  and position-by-position equal to the model binding: same raw ID, source
  interval, input column, model column and `raw_contribution` as the vector.
  Duplicates, reordering, relabelling, wrong source and swapped rows are
  refused.
* Each row's normalized `total` must equal `raw_contribution / scale` for one
  positive scale shared by the record; `score == baseline + (raw_prediction -
  raw_baseline)/scale` is also checked when present. The displayed share now
  uses the validated raw contribution vector (`aggregation:
  mean_abs_raw_shap`), never an arbitrary per-row total.
* `_feature_rows` emits rows in booster/model order (no magnitude sort), so the
  positional correspondence is a real invariant.
* `sanitize_slot_capture` + `ablation_strict._sanitized_captures` isolate a
  failed side: `baseline`/`variants[*].decision_attribution` keep coverage,
  decisions and a stable reason but carry no records, bindings, digests or
  numbers. The healthy side keeps its verified facts; top-level status is
  `unavailable` with `sides.{baseline,variant}` reasons. No zero fill, no
  fabricated `model_ref`.

### Tests

* `test_ac6004_decision_attribution.py` grows to 25 tests: missing
  prediction/baseline/vector, NaN/inf, bool/string/None, swapped rows, wrong
  row column/source/order, tampered totals/vector, normalized-score mismatch,
  side isolation into `_variant_report`, capped-partial and legacy
  `decision_slot_only`.
* `test_ac6004_30m_treeshap.py` adds the real-model invariant that feature rows
  stay in model binding order and match the raw contribution vector.

### Evidence (out of repo)

`/private/tmp/millionaire/64ee9db29116/ac6004-strict-report-rework/`
`run_report_rework.py` + `report-rework.{txt,json}`:
healthy `available`; each deleted field, `NaN`, `True` and the swapped pair are
`unavailable` with no variant numbers; `sides.baseline=available` keeps 4
features while `sides.variant=unavailable` has 0 and retains coverage/reason.

`/private/tmp/millionaire/64ee9db29116/ac6004-strict-slice/` still runs the real
double-run: 64 slots/192 records per side, 0 failures, rerun `0.0`, snapshot and
experiment id stable, serialized report keeps the actual predictions and
contributions.

## Final boundary — stop explaining once the record budget is full

Independent review found the bounded-collection contract still had one
counterexample: with `record_limit=1`, slot 1 was captured but the over-budget
slot 2 still called TreeSHAP; if that call raised, the whole side became
`unavailable` (2 calls, `dropped=0`, `failed=1`) instead of keeping slot 1 and
reporting `partial`.

`_Sink.reserve(slot, asset)` now claims budget **before** the explanation:

* a repeated `(slot, asset)` is free — no attempt, no skip, no count pollution;
* once `len(records) >= record_limit`, the request is counted in
  `skipped_records`/`skipped_slots` and the explainer is **not** called;
* requests inside the budget that genuinely raise still record a failure and
  isolate the side;
* coverage adds `skipped_records`, `skipped_slots`, `skipped_first_slot`,
  `skipped_last_slot`; `truncated` covers both dropped and skipped records.

Targeted tests (written red first) cover: cross-slot cap with an explainer that
would raise (actual calls `1`, status `partial`, `skipped=1`, `failed=0`),
same-slot remaining targets, duplicate requests not polluting counts, and a
real failure inside the budget still isolating the side.

Evidence (out of repo): `/private/tmp/millionaire/64ee9db29116/ac6004-capture-budget/`
`run_capture_budget.py` + `capture-budget.{txt,json}` — `explain_slot calls: 1`,
`status: partial`, coverage `{"attempted_records":1,"captured_records":1,
"skipped_records":1,"dropped_records":0,"failed_records":0,"truncated":true}`.

The real double-run remains healthy (`available`, 64 slots/192 records per side,
0 failed/skipped, rerun `0.0`) and the strict Web refusal regression still
passes. No Web expansion, report UI, model persistence or unrelated tree was
touched.

## Budget-count fix — a repeated over-cap key skips once

Independent oracle found one counting gap: with `record_limit=1`, resubmitting
the *same never-captured, already-over-budget* `(slot, asset)` bumped
`skipped_records` from 1 to 2 (the slot stayed 1), contradicting `reserve`'s
"repeats are free" contract.

The sink now keeps a separate `skipped_keys: set[(slot, asset)]`.  On an
over-budget request it records the key once and increments `skipped` only for a
new key; repeats of the same omitted key add nothing.  Distinct keys still each
count — same slot with a different asset and a different slot with the same
asset are separate.  Memory boundary: only the small `(slot, asset)` key is
retained for counting; no over-limit contribution payload, model or input frame
is stored.  Explanation calls and in-budget failure isolation are unchanged.

Written red first with the real `capture_decision` path (not `add`, not a
pre-captured duplicate): the tests failed at `skipped_records == 1`/`== 3` and
now pass in `test_ac6004_decision_attribution.py` (31 tests total, including
`test_repeated_skipped_request_is_counted_once` and
`test_skipped_counts_are_unique_per_slot_and_asset`).

Evidence (out of repo): `/private/tmp/millionaire/64ee9db29116/ac6004-budget-count/`
`run_budget_count.py` + `budget-count.{txt,json}`:
repeated key → `calls=1`, `partial`, `skipped_records=1`, `skipped_slots=1`,
`failed=0`, captured record kept; distinct keys → `skipped_records=4`,
`skipped_slots=3`, `calls=1`.

The real double-run is unchanged (`available`, 64 slots/192 records per side,
0 failed/skipped, rerun `0.0`); strict Web refusal, `ruff`, `mypy`, quality gates
and layout all pass.  No Web, report UI, model persistence, real trading, README,
images, public acceptance records or real configuration/market data touched.

## FR-6003 #3 — verified attribution folded into the existing ablation card

### Reachability check (before any change)

The strict CLI envelope (`millionaire backtest run --ablation-vs ... --remove-source-interval 1d
--json`) carries `data.attribution` with validated `status/sides/features/coverage/decisions`.
Existing report consumers were driven with that exact envelope:

* `strategy_presets._ablation_result_view(report)` renders the variant metric table; it does
  not read `attribution` (and the Web route refuses strict execution at admission).
* `studio_cards.ablation_result(item)` is the existing ablation/SHAP card used by the AI
  workbench preset card. It read only `variants[0].shap_top_features`, which is empty in the
  strict report (the numbers live in `attribution`), so it printed “SHAP：无可用归因” despite
  `attribution.status == available`.

So the strict report was standalone CLI JSON with no consumer displaying its verified block.
No new page, API, arbitrary path read or file import was added; the existing card and the
existing `attribution` data contract are reused read-only.

### Change

`studio_cards.attribution_section(attribution)` + small helpers render the existing contract:

* top-level status `available` → “可用”, `partial` → “部分覆盖”, `unavailable` → “不可用”
  with the contract `reason`; never the word “PASS”;
* separate `attribution-baseline` / `attribution-variant` blocks, each with its verified
  factor names (variant contains no removed daily factor), coverage (captured slots/records,
  truncation/skips/failures) and slot range from `decisions`;
* a legacy report without a slot `sides` block keeps the previous “SHAP：…” line unchanged.

### Falsifiable tests

`tests/unit/quantide/web/pages/test_ablation_attribution_card.py` (5): available shows real
baseline/variant factors + “64 槽/192 条”; partial is labelled “部分覆盖” and never “可用”;
unavailable shows its reason and keeps the healthy side; a legacy report and a legacy
date-based attribution block keep the old SHAP line. Written against the real contract via
`attribution_payload`, with the `id`-addressable blocks so baseline/variant cannot be confused.

### Evidence (out of repo)

`/private/tmp/millionaire/64ee9db29116/ac6004-report-reuse/` (`run_report_reuse.py`,
`report-reuse.txt/json`) feeds the **real** `backtest.run` envelope from
`ac6004-strict-slice/strict-report-envelope.json` into `ablation_result`:
baseline 8 factors (incl. `ma20_slope`), variant 3 (no daily factor), 64 slots/192 records
each; partial → “部分覆盖/已截断/超限省略 5”, no PASS; unavailable → “不可用 · variant 出现
已删除因子的贡献” with the healthy baseline retained. Strict Web execution remains refused.

Checks: 5 new card tests + 34 existing Web preset/AI-page tests + 67 AC-6004 strict/contract
tests pass; real double-run still `available` (64 slots/192 records, 0 failed/0 skipped);
`ruff`, `mypy quantide` (486 files), `scripts.check_quality`, `artifact_paths --check-layout`
pass. No Web route/page, real service/config, README, image or acceptance record touched.

## FR-6003 #3 — the completed CLI report reaches the existing report route

The previous slice reused the existing card renderer but had no trusted path from
a *finished* strict CLI report to a user-openable route.  This slice closes that:
a real `millionaire backtest run --ablation-vs … --remove-source-interval 1d` now
leaves its verified attribution readable at the existing
`/strategy/backtest/{portfolio_id}` overview, read-only, keyed by the run /
experiment id.  No new page, API, arbitrary file read or strict Web execution.

### Readiness fix found by running the real CLI

`research_cli._require_effective_datasets` built the strategy's default config
for a `None` variant preset.  In strict mode the variant is derived in memory, so
the gate checked the 30-name example pool instead of the selected preset and the
real CLI failed with `INSUFFICIENT_DATA`.  The gate now checks the baseline (and
any saved preset) only; the derived variant shares the baseline scope.

### Trusted association (no new store)

`factor_audit.record_strict_attribution` writes `strict_attribution`
(`experiment_id`, `role`, the verified `attribution` block, both run ids) onto the
run's **existing** per-portfolio audit binding — the same immutable record
`_freeze_experiment_binding` already writes.  `run_strict_ablation` calls it only
after `_strict_report` produced a validated block, so only a completed, verified
report is ever associated.  A run without a binding is skipped, never invented.

`factor_audit.strict_attribution_binding` is fail-closed: it requires the
binding's own frozen `run_id` to equal the opened portfolio, that portfolio to
exist in the active profile, and a structurally complete association
(experiment id, both sides, both run ids including this one).  Missing, wrong-id,
hand-edited and cross-profile copies therefore read as `None`.

`strategy_report_views._report_strict_attribution` renders the existing
`studio_cards.attribution_section` from that association in the overview; the
status wording (`可用` / `部分覆盖` / `不可用`) and reason come straight from the
verified contract, so `partial`/`unavailable` never look successful and the word
`PASS` never appears.

### Falsifiable tests

* `tests/e2e/web/test_strict_ablation_report_route.py` (real CLI, real DB, real
  app): runs the strict CLI child process on a fixed local market, then opens both
  executed portfolios at `/strategy/backtest/{id}` and asserts the verified block
  (experiment id, both sides' factors, `40 槽 · 120 条`, no `PASS`).  A plain
  backtest, a wrong id and a cross-profile binding copy show no block; rewriting
  the association to `partial` / `unavailable` renders that label, not success.
* `tests/unit/quantide/web/pages/test_strict_attribution_route.py` (7): the
  reader's guards (missing, wrong run id, no local portfolio, malformed) and the
  three status renderings.

### Evidence (out of repo)

`/private/tmp/millionaire/64ee9db29116/ac6004-route-probe/` — real CLI envelope
(`cli-stdout.json`, `summary.json`), `route-after-*.html`, and the negative probe
(`probe_negative.py`) showing missing / wrong / cross-profile all render no block
while the real runs show the verified numbers.

Checks: new e2e + 7 route tests pass; strict contract file (49) and the Web
card/route/strategy report/factor-audit batch (39) pass; `tests/unit/quantide/service`
research/CLI/readiness/ablation subset (75) and the real
`test_v05_research_cli_skill.py` (2) pass; `ruff`, `mypy quantide` (486 files),
`scripts.check_quality`, `artifact_paths --check-layout` pass.  Strict Web
execution remains refused; nothing staged/committed and no real profile, market,
service or README touched.

## FR-6003 #3 — reader hardening after independent review

Independent review reproduced two counterexamples at the read boundary
(`ac6004-route-independent.CnXxGk/association-oracle.json`):

* flipping the baseline record's `role` to `variant` was accepted, and the page
  then labelled the baseline record as the variant;
* replacing `attribution.sides.baseline` with a string was accepted, and the
  existing renderer raised `AttributeError`.

### Fix (no signature, no new store, no new entry)

* `factor_audit._complete_association` now requires a valid `role`, both side run
  ids non-empty **and distinct**, and the opened id to equal the run its `role`
  points at.  It also requires `sides.baseline`/`sides.variant` to be mappings,
  so a scalar side is rejected before the page is built.
* `studio_cards` now guards the consumption boundary: `_attribution_side`,
  `_feature_list`, `_slot_list` and `_coverage_line` accept only the nested
  types they render (dict / list), so a malformed block degrades to a hidden or
  honestly-empty view instead of raising.  The report page keeps opening.

### Falsifiable tests added

* Unit (`test_strict_attribution_route.py`, now 14): relabelled role, role that
  does not match the opened id, unknown role, non-distinct side ids, empty side
  id, scalar side block rejected; and a renderer test that a malformed nested
  block does not raise and stays honest.
* Real route (`tests/e2e/web/test_strict_ablation_report_route.py`): after the
  genuine run, flipping the baseline `role` and replacing `sides.baseline` with a
  string each hide the block while the report still opens (and the sibling real
  record still shows its numbers); the normal `partial`/`unavailable` rewrites
  still render those labels, never success.

### Evidence (out of repo)

`/private/tmp/millionaire/64ee9db29116/ac6004-route-independent.CnXxGk/fix/`
(`verify_counterexamples.py`, `counterexample-after.json`): `wrong_role` and
`malformed_side` both `accepted: false`, `page_hidden: true`; a valid association
still renders.

Checks: route tests 14 pass, e2e real-route 1 pass, AC-6004 strict/contract +
Web card/strategy-report/factor-audit batch 95 pass; `ruff`, `mypy quantide`
(486 files), `scripts.check_quality`, `artifact_paths --check-layout` pass.  No
signature, new store or new entry added; strict Web execution still refused.
