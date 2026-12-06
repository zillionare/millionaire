# AC-5221 / AC-5313 round 12: one narrow data-readiness gate for Web and CLI

Date: 2026-11-25

## Defect

A backtest could start on a market, symbol set or date window the local store
did not actually cover:

- The Web form and `millionaire backtest run` only checked strategy
  declarations, never the *effective* pool/market/window/interval, so a
  Shanghai-only store happily ran a Shenzhen selection.
- `backtest_run_payload` checked datasets **before** merging the preset and
  explicit params, so the checked pool could differ from the pool the engine
  read (and ablation never checked the baseline).
- Coverage was inferred from "the directory exists", so a non-empty directory
  with only far-future partitions or another market's rows counted as covered.
- ST/limit/adjustment coverage ignored the fused daily columns that the domain
  contract (`v0.5-002` §2) explicitly allows (`is_st`, `up_limit`/`down_limit`,
  `adjust` and their status columns), rejecting legal local stores.
- An enabled-but-unregistered, non-`PASS` or `STALE` provider was not refused
  with an actionable diagnostic.

## Delivered

### Shared scope and checks

- `quantide/service/run_readiness.py` (new): `RunScope`, `resolve_run_scope`,
  `check_run_readiness`, `require_run_ready`.
  - Explicit `symbols`/`pool`/`custom_assets` decide the markets.
  - `index_pit` resolves through the existing `IndexWeightStore`; a missing
    snapshot is `unresolved_universe`, never an implicit SH default.
  - Whole-market pools (`market_cap_trim`, `random_sample`) use
    `security_list_markets` (the security master's market set), falling back to
    `active_markets` only when no master exists, so a store with only SH bars
    cannot silently shrink "the whole market" to SH.
- `quantide/data/datasets/readiness.py` keeps declaration parsing, source and
  routing evaluation and the report; `quantide/data/datasets/coverage.py` (new)
  owns local/window coverage. `DatasetNotReady` carries
  `cli_diagnostic_code = "INSUFFICIENT_DATA"`.
- Source checks per dataset/market/interval:
  - an explicit registry enable key is authoritative: unregistered,
    non-`PASS`, capability-mismatched and `STALE` providers each get their own
    diagnostic and remedy;
  - with no key, the configured source (`get_data_source()`) is matched against
    `SOURCE_CAPABILITIES` (Tushare daily/calendar/stock/adj/ST/limit on
    SH/SZ/BJ; BaoStock `bars:30m`); an empty registry is not a pass.
- Local coverage is judged per market/asset/window, not "directory non-empty":
  far-future partitions, other-market rows and rows outside the window fail.
  Fused daily columns are accepted alongside `data/aux/*` and the
  `data/limit_price` partitions.
- Diagnostics list every gap with a concrete remedy (`provider enable`,
  `provider check/register`, `provider sync`, or the init wizard).

### Entry points

- Web `quantide/web/pages/strategy.py`: `_start_backtest_from_form` calls
  `require_run_ready` before launching; the existing 30m
  `validate_minute_backtest_coverage` stays after it. Nothing starts on a gap.
- CLI `quantide/service/research_cli.py`: `backtest_run_payload` loads the
  preset (and ablation baseline) first, then checks the merged effective
  config. `--ablation-vs` without `--preset` is refused before any run.
  `DatasetNotReady` becomes the structured `INSUFFICIENT_DATA` envelope
  (exit 4) instead of a traceback.
- `quantide/strategies/example/lightgbm_1d.py` declares
  `REQUIRED_DATASETS = ("bars:1d", "security_list", "st_status", "limit_price",
  "adj_factor")`, matching the columns it actually reads.

## Evidence

- `tests/unit/quantide/data/datasets/test_readiness.py` +
  `tests/unit/quantide/service/test_run_readiness.py`: declaration/source/
  routing/coverage, fused daily aux, SH-only store rejecting SZ, non-empty
  directory without window rows, far/other-market rows, unresolved universe
  never defaulting to SH, whole-market scope not shrinking, registry
  enable/STALE/unregistered, CLI preset merge and ablation, and the direct
  `require_run_ready` entry.
- `tests/unit/quantide/test_research_cli.py`: structured
  `INSUFFICIENT_DATA` envelope with exit 4 and no backtest started.
- `tests/unit/quantide/web/test_strategy.py`: Web POST is blocked before
  launch and shows the same diagnostic; the happy path still calls
  `validate_backtest_coverage` exactly once.
- `tests/unit/quantide/strategies/example/test_lightgbm_1d.py`: declared
  datasets equal the columns the strategy reads.
- Targeted rerun: 177 passed (readiness + run readiness + research CLI + Web
  strategy + LightGBM1D). Broader regression: 476 passed, 2 skipped.
- E2E: `tests/e2e/test_v05_research_cli_skill.py` 2 passed (210s); the
  daily/30m/monthly gate recheck journeys 4 passed (54s).
- `scripts.check_quality` four gates PASS; `mypy quantide` 479 files Success;
  `python -m scripts.artifact_paths --check-layout` passed; `git diff --check`
  clean. Artifacts stayed under `/private/tmp/millionaire/86bf9d000c05`.

## Boundaries and remaining gaps

- Built-in Tushare/BaoStock have no registry enable records, so there is no
  "enabled Provider key" evidence for them. The supported path is the current
  configured source plus the capability matrix; this is a scoped,
  declaration-level check, not live-source proof. `data_source_access`
  permission output is not used as blocking evidence.
- `LightGBM1DStrategy` also reads `daily_basic` and `index_weight`, but
  `FR-5307` does not declare them; they were deliberately not added to
  `REQUIRED_DATASETS`. A missing auxiliary/benchmark input therefore has no
  readiness diagnostic yet.
- Only strategies with `REQUIRED_DATASETS` are gated; an undeclared strategy
  keeps its previous behaviour.
- The workshop/wind-tunnel isolation exception (`require_datasets=False`,
  `coverage_bypassed`, `offline_market`) stays scoped to those isolated
  markets and is not reachable from normal Web/CLI requests.

## 1M sample-tunnel finding (not a round-12 regression)

`tests/unit/quantide/service/test_strategy_engine_tunnel.py` originally
asserted that all three built-in ML strategies pass the **sample** tunnel.
`LightGBM1MStrategy` cannot: the sample's `600519.SH` costs about ¥1,617 per
share, so one board lot (¥161,742) exceeds the default ¥100,000 per-name
budget. `buy_amount` floors to zero shares, the `next_open` intent never
completes, and 20 such intents plus the final month-end intent remain pending.
The round-7 contract says an unexecuted monthly intent makes S2 `INCONCLUSIVE`
(documented in `docs/strategy-wind-tunnel.md`), so `INCONCLUSIVE` is the
correct verdict. The old test passed only on HEAD, where neither the
pending-intent rule nor the `inconclusive` branch existed; reverting either one
restores a false pass. The test now asserts the documented verdict for 1M
(`INCONCLUSIVE` with the "月线 next_open 意图未执行" reason) and keeps `PASS`
for 1d/30m. The real evidence path for this strategy remains the signed local
market, where the gate already reports the default 30-name pool as
`INCONCLUSIVE` rather than shrinking it.

Related observation: the user-level
`~/.config/quantide/monthly-intents.json` still contains legacy
`strategy-tunnel`/`Probe` pending entries written before the isolated ledger
landed. The tunnel now binds a scratch ledger and no longer reads or writes
that file, so new runs are unaffected; the legacy file was left untouched
because it is real user configuration, and removing it needs explicit
confirmation.
