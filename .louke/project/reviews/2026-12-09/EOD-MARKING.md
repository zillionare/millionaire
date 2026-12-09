# EOD marking fix: verification evidence (2026-12-09)

Base: integrated commit `106663d`. Change: `quantide/service/backtest_snapshots.py`
(`mark_session_close`, `_session_close_prices`) and
`quantide/service/backtest_broker.py` (session boundary + final stop). Only the
backtest EOD snapshot path changed; no owner/immutable RC1 artefact was edited.

## Defect (from the independent RC1 certification)

The fill-day asset snapshot was written at the moment of each fill. A next-open
fill booked a freshly bought holding at the session's **open**, and an untouched
holding kept whatever mark it last had. The snapshot was never re-valued once
the raw close existed, so `assets.market_value/total` understated or overstated
the close mark on the day a position changed. Cash and fills were already
correct; only the mark was wrong.

## Fix

Once a session ends (the clock moves past it) or the run reaches its final
session, every held asset is re-marked at that session's raw close and the
complete asset/position snapshot for the day is rewritten in one transaction.
Untouched holdings are included. A holding with no quote keeps its prior mark
(no invented suspension price). Cost basis, fees already charged, T+1
availability and corporate-action share counts are preserved.

## Independent close-mark verification (frozen RC1 inputs, fresh copies)

Each case was run through the real `BacktestRunner` on a fresh copy of the
frozen RC1 data home. EOD totals were compared against the pre-existing
independent close-marked series (`certify-rc1.jlGI1i/*/eod-audit.csv`) or a
from-scratch rebuild of cash + shares × raw close.

| Case | Window | Before fix (mismatch days / max abs) | After fix |
| --- | --- | --- | --- |
| DualMA (observed) | 2024-01-02..05-31 | 0 (already close-marked) | 99/99 days exact, 14/14 fills |
| MonthlyMA (controlled) | 2024-04-29..12-30 | 0 | 166/166 days exact |
| RuleRotation (controlled) | 2024-11-11..12-30 | 4 EOD days | 37/37 days exact, 8/8 fills |
| Rule30m (controlled) | 2024-11-11..12-30 | 2 EOD days | 37/37 days exact, 4/4 fills |
| LightGBM30m (3 sessions) | 2024-11-11..11-13 | 3/3 days (−2144/−2050/−3241) | 3/3 days exact |
| LightGBM30m (10 sessions) | 2024-11-11..11-22 | 10/10 days (up to −3440) | 10/10 days exact, 0 diff |

RuleRotation and Rule30m per-trade prices, quantities and cash are unchanged;
only the EOD mark moved to the close. Fill-time/next-open causality, fees and
T+1 are untouched (verified by the fill ledgers staying identical and by the
committed BT1-BT9/AC-6001 suites).

## Follow-up (commit 6525024)

- **Real close callback sees the settled mark.** The day switch and the final
  session now call `mark_session_close` *before* `on_day_close`, so the 15:30
  callback reads the raw-close mark instead of the fill-time mark. The call is
  idempotent per session, so the subsequent clock crossing re-settles without
  rewriting unchanged facts; the next session's 09:30 `on_day_open`/`on_bar`
  only see the settled prior close, never a future one.
- **Market-fixture leak fixed.** `offline_market` leaves
  `daily_bars._store_path` pointing at a deleted temporary parquet (it only
  clears `_initialized`), so a later same-process test read a missing store.
  The EOD runner tests now snapshot/restore every `daily_bars`/`daily_basic`
  singleton attribute on both normal and exception exit, pinned by a unit test.
- **Tests.** `test_backtest_eod_snapshot.py` grows to 9 (adds close callback
  sees the close mark, open does not leak, final close settles exactly once);
  `test_backtest_eod_runner.py` grows to 3 (adds the restore guard). The close
  and final-close callback tests fail on the pre-follow-up code.
- **Regression.** 99 tests across the backtest suite pass in one process;
  the EOD-runner + `test_dual_ma_accuracy` same-process combination passes with
  coverage on. Frozen RC1 parity is unchanged (99/166/37/37 days exact, fills
  identical; LightGBM30m 10 sessions exact). `check_quality`, `mypy quantide`
  and `--check-layout` all pass.

## Automated tests added

- `tests/unit/quantide/service/test_backtest_eod_snapshot.py` — 6 isolated
  invariants (fresh buy re-measured at close, no-trade untouched holding,
  multiple assets, suspended holding keeps prior mark, final-session frozen
  holding, fees/cost basis preserved). All fail on `106663d`, pass on the fix.
- `tests/unit/quantide/service/test_backtest_eod_runner.py` — 2 real
  `BacktestRunner` daily cases (multi-day marking and a final-session buy),
  rebuilding expected equity from the trade ledger. Both fail on base.

## Commands

- `python -m pytest tests/unit/quantide/service/test_backtest_eod_snapshot.py \
   tests/unit/quantide/service/test_backtest_eod_runner.py` → 8 passed.
- Regression set `test_backtest_broker`, `test_bt1_bt9_causal_execution`,
  `test_bt4_bt8_ledger_execution`, `test_ac6001_next_open_order_clock`,
  `test_ac6001_backtest_close_chain`, `test_runner`,
  `tests/e2e/backtest/test_dual_ma_accuracy.py` → 91 passed.
- `python -m scripts.check_quality` → all checks PASS. `python -m mypy quantide`
  → success (551 files). `python -m scripts.artifact_paths --check-layout` →
  passed.

## Pre-existing, unrelated failure observed

`tests/unit/quantide/service/test_ac6001_final_acceptance.py::
test_next_open_uses_the_closed_signal_and_waits_for_the_next_tradable_open`
fails identically on the untouched base commit `106663d` (paper next-open intent
draining), so it is not caused by this change.

## Raw evidence

Run scripts, per-day rebuild CSVs and fresh data copies live outside the
checkout under
`/private/tmp/millionaire/86bf9d000c05/work/eod-repro.N4bgLH/`. The original
independent RC1 evidence at
`/private/tmp/millionaire/86bf9d000c05/work/certify-rc1.jlGI1i/` was only read,
never overwritten.
