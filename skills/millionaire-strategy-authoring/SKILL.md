---
name: millionaire-strategy-authoring
description: Write a Millionaire strategy, pass the S1–S5 strategy wind tunnel and only then enter paper trading, without weakening any gate.
---

# Millionaire strategy authoring

Use this skill when an AI agent is asked to write a trading strategy for
Millionaire (a rule strategy or an ML-strategy variant). The CLI is the source of
truth; the Web AI workbench calls the same service functions.

## Non-negotiable discipline

1. Start from a template, then edit only the generated file:
   `millionaire strategy init <id> --template <name> --json`.
   `quantide/` is the framework and is **not** editable; put every custom helper
   in the user strategy directory next to your strategy file. The fingerprint
   signs your strategy file, the user-directory modules it imports, and the
   source of any factor plugin you use — not framework modules.
2. Run `millionaire strategy check <id> --json` before claiming anything works.
   Add `--start/--end` to replay the signed **local** market; that is the only
   evidence that can clear the simulation gate. Without a window the check runs
   the committed sample set and reports `evidence: offline_sample` with
   `paper_eligible: false`, so a sample `PASS` never authorises real data.
3. Never change check thresholds, seeds, cutoffs, tolerances, the checker version
   or `scripts/check_quality.py` to turn `FAIL` into `PASS`.
4. Only a **current** `PASS` may enter paper trading. `FAIL`, `INCONCLUSIVE`,
   `STALE` and `UNVERIFIED` all block the simulation gate. Editing the strategy,
   its parameters, the range or a single local bar makes an old `PASS` `STALE`;
   re-run the check.
5. Backtests may run on a non-`PASS` strategy, but the report must show the
   badge. Do not describe such a run as validated. A 30m/1M strategy whose local
   replay is not wired is `INCONCLUSIVE` for paper and still backtests.

## Closed loop

```bash
millionaire strategy list --json
millionaire strategy init my_breakout --template rule_30m --json
millionaire strategy check my_breakout --start 2024-01-01 --end 2024-12-31 --json
millionaire backtest run --strategy my_breakout --start 2024-01-01 --end 2024-12-31 --json
```

Exit codes: `0` PASS or a normal `init`/`list`/backtest; `2` parameter or
declaration error; `3` wind-tunnel FAIL; `4` INCONCLUSIVE/STALE/UNVERIFIED or a
backtest refused for missing datasets.

## The five checks

| Check | What it proves |
| --- | --- |
| S1 contract | declaration complete; no network, clock, forming bar or direct file access |
| S2 smoke | the sample range runs and trades; zero trades is INCONCLUSIVE |
| S3 future | perturbing data after a cutoff changes nothing before it |
| S4 account | cash and positions conserved; a sell beyond fill-time availability is FAIL |
| S5 determinism | the same inputs and seed give the same result twice |

## A-share traps checklist

1. **T+1 availability is judged at the fill time.** A lot bought today cannot be
   sold today. Check `avail` at the fill moment, not at the decision moment, and
   never rely on the broker rejecting an oversell.
2. **`next_open` duplicate orders.** Before queuing, check that no order for the
   same asset is already pending.
3. **Forming bars.** Always `include_forming_bar=False`; a forming bar changes
   under you and leaks the future.
4. **Limit-up / limit-down.** A limit-up buy and a limit-down sell (including a
   limit-down open) cannot fill. Record them as unfilled intents and re-decide on
   the next bar; never synthesise a limit price when it is missing.
5. **Cross-interval alignment.** A daily factor from day d is usable only from
   d+1's first bar. Month-end factors use the last closed month only.
6. **Label leakage.** A label's exit must be earlier than the decision point.
   Purge (and embargo if needed) before training; never label with an intraday
   round trip that T+1 makes impossible.

## Reporting

Report the actual status, the checks that ran, and the first difference when
something failed. Never present `INCONCLUSIVE` or `STALE` as a pass, and never
claim a Shadow-Run result you did not produce.
