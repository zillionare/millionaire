# AC-5318 round 7: signed local 1M gate

Date: 2026-11-25

## Delivered

- Added a distinct `local-monthly:` signature (`local-monthly-v1`) over the
  daily OHLCV history the monthly strategy aggregates, the strategy's declared
  warm-up (`HISTORY_TRADING_DAYS`, 800 sessions for `MonthlyMAStrategy`), the
  replay window, and the real open-session calendar through the next session
  after the window's last month. The daily header/bytes and the 30m path are
  unchanged.
- The 1M reader refuses, rather than repairs: a calendar that does not reach
  the next session after the end month, fewer warm-up sessions than the
  strategy declares, a missing warm-up or window bar, duplicate `(asset, date)`
  rows, NaN/Inf in daily numeric fields, non-positive prices, negative
  volume/amount, and missing adjustment/ST/limit rows inside the matching
  window. Warm-up auxiliary gaps stay signed as nulls, never filled.
- Wired 1M through `strategy check --backtest`, the Web async gate job, current
  verdicts, S3 cutoffs, isolated replay and the paper gate:
  - S3 cutoffs are the actual signed month-end trading days
    (`materialized_month_ends`), so a cutoff never lands on a non-trading day
    and never scans a future month.
  - The replay records the durable monthly intent ledger from the isolated
    child. Its signal date (month-end) is the S3 comparison key; its later
    09:30 fill is excluded from the prefix, so an intent created before the
    cutoff does not look like look-ahead.
  - If the window ends with an unexecuted `next_open` intent, S2 is
    `INCONCLUSIVE` with the reason, instead of passing on a decision whose
    execution could not be observed.
  - `paper_execution_gap` admits only strategies that use the shared monthly
    intent path (`MonthlyMAStrategy`, `LightGBM1MStrategy`); any other 1M
    strategy stays `INCONCLUSIVE`.
  - Alignment rules record `actual_month_end_only`, `next_open`, `09:30`, and
    the signed month-end/next-session calendar.
- The isolated replay now roots the monthly intent ledger in its own scratch
  directory for 1M runs, so a gate check can never read or overwrite the user's
  live ledger.
- The paper runtime resolves a 1M strategy's `signal_asset` as its symbol
  (previously only `symbol(s)/asset(s)/security/...` aliases were read), so the
  deployed instance builds quotes for the asset it actually trades.
- Added `tests/e2e/support/monthly_seed.py` (real 2021–2024 daily warm-up from
  committed fixtures, 2024 execution rows from the committed extended-bar
  fixture) and `tests/e2e/web/test_monthly_gate_recheck_journey.py`.

## Evidence

- `test_real_monthly_backtest_recheck_and_first_paper_deployment` (real Web
  POST, real `BacktestRunner`, persisted DB run, Dev Stub paper profile):
  1. A finished 1M DB backtest with real trades is created through
     `/strategy/MonthlyMAStrategy/backtest/run`; its gate badge starts
     `UNVERIFIED`.
  2. The first `/deploy/paper` is refused; no paper account or runtime exists.
  3. The real asynchronous Web gate job writes a `local-monthly:` report with
     S1–S5 all `PASS`; S2 reports trades > 0 and S3 reports cutoffs > 0.
  4. Changing the persisted commission is refused with no side effects.
  5. Changing one signed month-end daily close is refused as stale local
     content with no side effects.
  6. Restoring the signed input lets the first isolated Dev Stub paper account
     be created; its runtime interval is `1M` and `resolve_execution` confirms
     explicit, queued `next_open`.
  7. Every backtest trade timestamp is 09:30 on the first actual trading day of
     its month, and no trade happens on the month-end decision day.
- Unit regressions: signature/digest/materialisation, calendar-without-next-
  session refusal, missing warm-up bar, 1M gate UNVERIFIED → stale, missing
  intent execution → `INCONCLUSIVE`, LightGBM 1M default pool stays 30 members
  and stays `INCONCLUSIVE` on this fixture, and a monthly intent decision
  before a cutoff is compared without its later fill state.
- CLI regression: `strategy check --backtest` routes a persisted 1M run through
  the local recheck and reports `local_market`/`paper_eligible`.

## Boundaries (not claimed)

- `LightGBM1MStrategy`'s 30-name default pool has no complete real local
  coverage here; it remains `INCONCLUSIVE` and the pool was not shrunk.
- Real production market data and a real Provider were not used. All runs used
  temporary fixture stores under `tmp_path` and the isolated Dev Stub profile.
- 1M paper execution is verified through the shared intent contract and the
  saved runtime plan; no live trading or real account was touched.
- Non-monthly-intent 1M strategies are deliberately not admitted to paper.

## Timing

- Handoff (15:15) → first source edit (≈15:31): ≈15 min, spent reading the
  `MonthlyMAStrategy` month-end/next-open contract, `aggregate_monthly`, the
  `BacktestRunner` `FrameType.MONTH` clock, and `MonthlyIntentStore`.
- Handoff → first test run (15:50): ≈35 min; the first suite was the existing
  snapshot/monthly/engine regression set (46 passed) before adding new tests.
