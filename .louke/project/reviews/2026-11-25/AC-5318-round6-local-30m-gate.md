# AC-5318 round 6: signed local 30m gate

Date: 2026-11-25

## Delivered

- Added a distinct `local-30m:` content signature over the strategy's scoped
  closed minute bars, the daily OHLCV/adjustment/ST/limit rows used by intraday
  reads and fills, the effective open-session calendar, security metadata, and
  daily-basic data. Materialisation and isolated-child digest verification use
  those same frames. Daily snapshot identity/header behavior remains unchanged.
- Wired `30m` through local market preparation, closed-bar S3 cutoffs, real
  engine replay, persisted-backtest CLI recheck, current verdicts, and the paper
  gate. `1M` remains explicitly unsupported and `INCONCLUSIVE`.
- Reject NaN and +/-Inf in minute OHLCV/amount and signed daily numeric inputs;
  retain zero volume/amount. Reject current/future parquet rows after the latest
  closed slot in the configured market timezone. The parquet storage reader
  documents historical closed bars, but its generic append/range-read path does
  not enforce that invariant, so the signature boundary now does. Invalid input
  is refused, never filtered or repaired.
- Added an independent deterministic eight-slot fixture generator derived from
  committed 2024 daily bars. Added digest, slot coverage, non-finite, zero-volume,
  forming-bar, materialisation, stale-report, sample-isolation, execution-mode,
  S3 look-ahead, and default-pool refusal regressions.

## Evidence

- The `Rule30mStrategy` local fixture ran the real isolated backtest engine with
  real fills: S1–S5 PASS, including S2 trades, S3 bar-level truncation, S4
  account checks, and S5 deterministic reruns. The public
  `strategy check --backtest <id> --json` CLI route rechecked its 30m identity,
  wrote the report, and returned `PASS`/`paper_eligible=true` for the unchanged
  signed market. A separate HTTP journey installed the rule via `strategy init`,
  created a finished/fill-bearing 30m DB backtest through the normal Web POST,
  blocked the first deployment, ran the real asynchronous Web gate job, and
  read the persisted `local-30m:` PASS report.
- Before the first successful deployment, that journey independently changed
  the deployment commission and one closed minute bar; both Web deployment
  POSTs failed with no paper runtime/account side effects. Restoring the signed
  input allowed the first isolated Dev Stub paper account. The saved 30m
  instance retained `fill_mode=next_open`; `resolve_execution` confirmed queued,
  explicit `next_open` (next-bar-open) semantics.
- Changing one signed minute bar made the previous verdict `STALE`; a missing
  slot, forming/non-slot bar, non-finite minute/daily value, unsupported fill
  mode, or empty minute store failed closed as `INCONCLUSIVE`. Offline sample
  evidence did not authorize local 30m data.
- The intentional daily-close-peek mutant had baseline S2 PASS with two real
  T+1 fills, then S3 FAIL at `2024-01-05T13:30:00` when the intraday perturbation
  changed a pre-cutoff order. Its other account/determinism checks passed.
- The LightGBM 30m default configuration remained at all 30 pool members and
  returned `INCONCLUSIVE` on the one-symbol/7-session fixture; it was not
  silently shrunk or represented as tested. Full default-pool training still
  requires coverage of the configured pool and its 480-bar training window.
- Regression suite: 142 passed across local daily/minute snapshots, gate,
  strategy engine/tunnel, CLI, strategy parity, and intraday/30m Shadow tests;
  after adding the default-pool case, the complete `test_strategy_gate.py` run
  passed 31 tests. The Web daily async recheck journey passed 2 tests. The added
  real 30m Web backtest/recheck/deploy journey passed 1 test; targeted 30m
  broker-clock, coverage, T+1, ledger, and Shadow tests passed 18 tests.
- `scripts.check_quality`: PASS (Ruff, cognitive complexity, duplication/size,
  web payload). `mypy quantide`: PASS, 475 source files. Targeted Ruff: PASS.
  `scripts.artifact_paths --check-layout`: PASS. `git diff --check`: PASS.

## Remaining boundary

`1M` local signing/replay is not connected. The tested 30m market is a
deterministic offline fixture, not live/provider data; no real account, order,
service deployment, publish, or release action was performed. The built-in
LightGBM 30m default-pool PASS remains unverified because the available fixture
does not cover 30 names over its required training history.

No commit, staging, push, tag, release, or merge was performed. The only paper
deployment was the isolated Dev Stub account created by the passing test.
