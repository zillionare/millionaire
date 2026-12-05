# AC-6004 first slice — strict source-interval ablation (LightGBM30mStrategy)

Date: 2026-12-03 (rework after independent acceptance) · branch `codex/v06-002-factor-plugins`
· worktree `millionaire-v06-002-factors`. All changes are uncommitted; no stage/commit/push/
tag/release and no real service, account or provider call was touched.

## Rework scope (this round)

Two blockers were raised against the first delivery and are fixed here.

1. **Experiment identity ignored the effective contract.** The independent check ran the
   same presets on the same fixed snapshot with `AblationStudySpec.params` setting the actual
   `top_k` to 2 and 4: `effective_contract_hash` differed but `experiment_id` was identical.
   Cause: the identity payload bound strategy/interval/window/fees/preset hashes/snapshot/factor
   diff only, so shared parameter overrides that change the effective contract (pool, `top_k`,
   training windows, label kind, execution) were invisible.
2. **Web strict entry was not process-isolated.** `preset_ablation_run` ran the strict ablation
   via `asyncio.to_thread`; `_run_snapshot_backtest` swaps the process-wide calendar, market,
   strategy caches and coverage preflight through `offline_market`/`coverage_bypassed`. The
   `MARKET_LOCK` only serialises strict ablations against each other, so other readers in the
   long-lived server could observe the isolated market.

## Fix 1 — identity binds the canonical effective contract

`_strict_configs` now returns the hash of the canonical effective contract it actually built
(`strict_contract` over the real baseline config: pool/universe, `top_k`, training windows,
label kind, fees, seed, fill mode/variant/lead). That hash is carried into the report and into
the identity payload:

```
experiment_id = sha256({
  strategy_id, strategy_interval, start, end, principal, seed,
  commission, stamp_tax, transfer_fee, min_commission,
  data_snapshot,                      # signed snapshot digest
  feature_diff_hash,                  # exactly which factors were removed
  baseline_preset_hash, variant_preset_hash,
  effective_contract_hash,            # canonical effective contract actually run
})
```

Only deterministic content enters the payload. Random portfolio ids, scratch/data paths,
`data_home` and wall-clock timestamps are absent, so:

* the same content rerun keeps the same id (proven by the real 2/4/2 rerun below);
* any change to shared parameters or the effective universe changes the id.

The report now also carries `identity_payload`, the exact mapping whose hash is
`experiment_id`, so a reader can recompute and re-verify it without guessing the fields.

## Fix 2 — Web admission refuses the strict mode until subprocess wiring exists

Chosen option: refuse at admission with an actionable message (no partial isolation claimed,
no change to the legacy ablation entry, no real profile touched).

* `_ablation_form()` no longer renders the strict `remove_source_interval` select; it states
  that the strict mode is CLI-only for now and why.
* `preset_ablation_run` rejects any submitted `remove_source_interval` before building the
  spec or touching the market, redirecting with the remaining wiring list:
  1. run `run_strict_ablation` through `process_runner.run_isolated` (`spawn`);
  2. the child binds only the caller's config home and replays the signed snapshot without
     writing parent-process singletons;
  3. return the JSON report and verify the snapshot digest.
  The message points at the working CLI form.
* `MARKET_LOCK` is documented as in-process serialisation only, not isolation.

Legacy web ablation (`/presets/ablation/run` without the strict field) is unchanged and still
covered by its original test.

## Delivered contract (unchanged from the first slice)

`AblationStudySpec.removed_source_interval` (opt-in) turns `run_ablation` into the strict path
(`quantide/service/ablation_strict.py`); every other caller keeps the legacy preset-vs-preset
behaviour.

| Guard | Rejection code |
| --- | --- |
| strategy interval is `30m` (1M/1d deferred) | `unsupported_strategy` |
| declared removal interval is `1d` | `unsupported_removed_interval` |
| baseline actually has `1d` factors | `nothing_removed` |
| at least one factor is kept (never falls back to defaults) | `empty_subset` |
| saved variant = baseline minus exactly the declared interval, same strategy/interval/`label_kind`/`strategy_params`/interval summary | `not_equivalent_run` |
| canonical effective contract identical apart from `features` | `not_equivalent_run` |
| execution variant is `next_open` | `unsupported_execution` |
| both runs replay one materialised, content-hashed local snapshot (re-verified before/inside/after each run; optional caller pin) | `snapshot_unavailable` / `snapshot_mismatch` |

## Identity evidence (real runs, isolated fixed market)

`/private/tmp/millionaire/64ee9db29116/ac6004-slice1/run_identity_check.py` seeds one isolated
store and calls the real CLI payload entry three times on the same preset/snapshot/window,
passing `params={"top_k": ...}`:

| run | top_k | experiment_id | effective_contract_hash |
| --- | --- | --- | --- |
| 1 | 2 | `fac72ffd…038e60` | `2c4d407c…718d04` |
| 2 | 4 | `ce783614…a65ee15` | `c2ba0be5…50eb9d` |
| 3 (rerun of 1) | 2 | `fac72ffd…038e60` | `2c4d407c…718d04` |

* different effective contract → different id: **true**
* same content rerun → same id: **true**
* one signed snapshot for all three: **true**
  (`local-30m:3440f140e43720906e91f98338bfe84b4f93f3aaf41c42e5e522e87b42908ecf`)
* identity payload contains no `portfolio_id` / `data_home` / `generated_at`: **true**

Full text: `/private/tmp/millionaire/64ee9db29116/ac6004-slice1/identity-check.txt`.

## Real comparison evidence (unchanged numbers, new identity)

`run_real_comparison.py`, window 2024-05-06 ~ 2024-05-24, `next_open`, pool 20, `top_k=3`,
`train_window_bars=480`, `retrain_bars=40`, `min_history_bars=60`, seed 42.

* snapshot `local-30m:b51f00855329750c8f6eeb5412ea98c81ef62dd78c823466b96af280eb97d7f2`
* kept 30m: `m30_open_return, m30_vwap_dev, m30_volume_ratio, m30_realized_vol,
  m30_limit_distance`
* removed 1d: `rev_5d_shrink_vol, ma20_slope, intraday_ret, overnight_gap, vol_ratio_5_20`
* experiment id `49684d1df4c80960bab448b360cd16ec0ce24a602ddb5f15110b7d2db216a5cb`
  (changed from the first delivery because the effective contract is now bound; identical on
  a repeat run of the same content)
* baseline annual -48.72 %, max DD -3.74 %, Sharpe -4.62, turnover 285.62, fees 4742.63,
  trades 77
* variant annual -43.98 %, max DD -3.39 %, Sharpe -3.89, turnover 289.30, fees 4899.85,
  trades 79
* deltas (variant − baseline): annual +4.74 pp, total +0.47 pp, max DD +0.35 pp,
  Sharpe +0.73, Sortino +0.87, Calmar +0.04, turnover +3.68, fees +157.23, trades +2
* attribution `unsupported_strategy`, both `model_ref` empty

Raw report: `/private/tmp/millionaire/64ee9db29116/ac6004-slice1/ac6004-report.json`.
Single-snapshot, single-window contract evidence — not a claim about real-market factor value.

## Tests added / changed this round

`tests/unit/quantide/service/test_ac6004_source_interval_ablation.py` (18 tests):

* `test_experiment_identity_binds_the_effective_contract` — same top_k → same id,
  top_k 2 vs 4 → different id, payload has no portfolio/path/clock.
* `test_strict_configs_hash_changes_with_the_shared_parameters` — the exact reviewed
  regression at the config layer; changed `pool` also moves the hash.
* success case now also asserts `experiment_id == hash(identity_payload)` and that the
  payload's contract hash equals the reported one.

`tests/unit/quantide/web/test_strategy_presets.py`:

* `test_ablation_route_refuses_strict_removal_until_subprocess_isolation` — the strict field is
  rejected before `run_ablation` is called; the redirect lists `process_runner`, `spawn` and
  the CLI form; the form no longer renders the strict select.
* legacy worker-thread ablation test unchanged and passing.

All previously delivered negative cases still pass (empty subset, non-`1d` removal, changed
pool/`top_k`/training params, saved-variant mismatch, snapshot pin mismatch, mutated snapshot,
non-30m strategy, CLI forwarding, legacy path).

## Checks run

```
python -m scripts.artifact_paths --run python -m pytest \
  tests/unit/quantide/service/test_ac6004_source_interval_ablation.py \
  tests/unit/quantide/service/test_v05_factor_presets.py \
  tests/unit/quantide/web/test_strategy_presets.py \
  tests/unit/quantide/test_research_cli.py \
  tests/unit/quantide/service/test_run_readiness.py
→ 71 passed

python -m ruff check <changed files>              → pass
python -m mypy quantide                            → 485 files, no issues
python -m scripts.check_quality                    → lint/line-width, cognitive complexity,
                                                     duplication-and-size, web-payload PASS
python -m scripts.artifact_paths --check-layout    → Repository layout passed
git status --short                                 → only intended files (no data/dist/site/
                                                     build/packaging/quality-reports/.sesskey)
```

## Boundaries / not done

* **Web subprocess wiring is not delivered.** The strict mode is refused at the web admission
  point with the remaining wiring list; the CLI path is the supported entry. `MARKET_LOCK` is
  explicitly documented as in-process serialisation, not isolation.
* SHAP is **not** delivered: the 30m strategy declares no attribution, the report says
  `unsupported_strategy` with empty model refs, and no per-decision model persistence was
  added. Same-model SHAP stays a separate acceptance.
* 1M and 1d strategies are rejected by this contract (`unsupported_strategy`).
* COC/live gates, default presets and legacy ablation behaviour unchanged.
* Evidence runs use a deterministic synthetic local market (documented generator), not
  production data; they prove the contract and wiring, not real-market performance.
