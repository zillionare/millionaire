---
name: millionaire-provider-authoring
description: Write a Millionaire dataset provider, pass the data wind tunnel, register it and sync it without weakening any gate.
---

# Millionaire provider authoring

Use this skill when an AI agent is asked to connect a new data source (an open
library, a public API, a local file) to Millionaire as a **dataset provider**.
The CLI is the source of truth; the Web data-source page reads the same
registry.

## Non-negotiable discipline

1. Write one provider file at a time and run `millionaire provider check`
   before registering or syncing.
2. Never change tolerances, coverage floors, sample files, the checker version
   or `scripts/check_quality.py` to turn `FAIL` into `PASS`.
3. Never fabricate a value to make a comparison pass. Unknown stays `NULL` with
   a `*_status` reason.
4. `PASS` is only valid while the provider source, its declaration and the
   sample set version/digest all match the persisted fingerprint. Editing the
   file makes the record `STALE`; re-run the check.
5. Declare only what you actually deliver. A provider that serves one dataset
   is legitimate; claiming coverage you do not have is not.
6. Never write a token into the repository, a log, a report or a JSON output.

## Closed loop

```bash
# 1. Create a template in the provider directory.
millionaire provider init my_st --dataset st_status --market SH,SZ --json

# 2. Edit only the generated file, then run the wind tunnel.
millionaire provider check my_st --json

# 3. If FAIL, read diagnostics[].first_difference (dataset/asset/date/field/
#    expected/got/case/hint), fix the mapping and rerun. If INCONCLUSIVE,
#    widen the declared range or add the missing case coverage.

# 4. Register only after a current PASS, then enable one key and sync.
millionaire provider register my_st --json
millionaire provider enable my_st --dataset st_status --market SH --json
millionaire provider sync my_st --start 2024-01-01 --end 2024-12-31 --json
```

## Field, unit, time and missing-value checklist

| Item | Rule |
| --- | --- |
| Price | yuan, original (unadjusted); never pre-adjust, never round |
| Volume | lots (1 lot = 100 shares); divide vendor share volume by 100 |
| Amount | thousand CNY; divide vendor yuan amount by 1000 |
| Daily `date` | trading day, exchange local date |
| 30m `date` | bar **close** time with `Asia/Shanghai`, e.g. `10:00` = 09:30–10:00 |
| Unknown value | `NULL` plus `*_status` in `ok/suspended/no_permission/unpublished/not_applicable` |
| Suspended bar | keep the row, `price_status="suspended"`, OHLC `NULL` |
| No authoritative data | do **not** declare the dataset; return `NOT_SUPPORTED` |

## Common failures and what they mean

- `成交量疑似单位不是手` — you stored shares; divide by 100.
- `成交额疑似单位不是千元` — you stored yuan; divide by 1000.
- `数值接近但不相等，疑似被舍入` — you rounded a price; keep the vendor value.
- `疑似用当前名称回填历史 ST 状态` — you used today's snapshot for history.
- `缺少关键 case` — your declared range does not intersect a required sample case.
- `样本行数 … < 下限` / `交易日数 … < 下限` — the intersection is too small to conclude.

## Reporting

Report the actual `status`, the compared range, the coverage report and the
first difference. Never describe an `INCONCLUSIVE` or `STALE` result as a pass.
