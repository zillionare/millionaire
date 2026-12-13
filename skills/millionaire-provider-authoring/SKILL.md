---
name: millionaire-provider-authoring
description: Author historical dataset providers and data-only realtime quote mappings for millionaire.
---

# Millionaire provider authoring

Use this skill when an AI agent is asked to connect a new data source (an open
library, a public API, a local file) to Millionaire as a **dataset provider**.
The CLI is the source of truth; the Web data-source page reads the same
registry.

## Identify the requested feed before creating a file

- Intraday **live quotes**, opening snapshots for paper trading, or replacing
  the optional Tencent 30-day demo are **not** historical datasets. Do not
  create a `bars:1d` or `bars:30m` provider for these. The demo expiry is a
  product limit, not evidence that the upstream service is shutting down.
  Do not change the trial record or promise permanent access.
- For realtime, use **AI工坊 → ＋ 创建会话 → 实时行情源**. The workshop accepts
  data only (`write_quote_plan`, `check_quote_schema`), never executable Python.
  Use the existing authorized Tushare or trial-limited Tencent adapters, or map
  a public HTTPS GET JSON snapshot list using redacted field and unit examples.
  No credentials, host selection, shell, or activation in model tools. Do not
  ask the user to review code. See `docs/quote-extensions.md` for the contract.
- Start from the user's goal. For “my quotes expire in 30 days, keep my
  simulation running” do not ask for a provider, URL or mapping. Use
  `write_quote_plan` with `{"source":"auto"}`, then `check_quote_schema`.
  Local selection prefers recent, credential-matched snapshot and price-band
  checks. Report the candidate and whether it shares the demo's upstream.
  Honor exclusions: for another upstream than the demo, exclude `qt_text` via
  `{"source":"auto","exclude":["qt_text"]}`. If no option fits, ask what
  other service they have access to, not for technical implementation details.
- For explicit personal Tencent requests use `{"source":"qt_text"}`. The app
  supplies the address, decoder and sample set. Never require a JSON proxy,
  code review or field questionnaire. Respect prior user confirmation; never
  infer permission from reachability. The user confirms rights before starting
  observation. Requests are minute-batched, up to 100 symbols. Respect refusals
  and rate limits. Only custom JSON requires a user-supplied endpoint.
- A schema pass is not live evidence. Schedule a separate trading day via the
  UI, without publishing to paper accounts. Require at least 10 distinct SH/SZ
  securities across both markets (default 6 each). Optional BJ names do not
  count toward the minimum. Check the 09:25 opening print,
  eight windows, 15:00 close and cumulative totals against independent raw
  daily bars and price bands. Missing evidence is not PASS. Only the user can
  select the verified version for the next startup. Do not suggest copying a
  trial or manual Python installation as part of this workflow.
- For user-submitted one-day differences, compare realtime vs unadjusted
  reference values by symbol and field. Check units, cumulative totals, field
  mapping and timestamps. Do not discard outliers or relax tolerances to pass.
  Recheck the schema after a fix and require a new day of observation.
- If the user needs both, separate the deliverables and confirm which to do
  first. If a source is ambiguous, ask which consumers need the data.

## Historical request contract

Use `quantide.data.datasets.ports` and `quantide.data.datasets.schema` as
the contract. Never insert placeholders, deliberate import errors or network
probes into a plugin to discover fields. Import must only define the provider;
perform authorized reads in `read(request)`.

- Dataset IDs: `calendar`, `security_list`, `bars:1d`, `bars:30m`, `st_status`,
  `limit_price`, `adj_factor`, `security_history`. For bars explicitly set
  `DatasetCapability(dataset="bars:1d", markets=("SH", "SZ"), interval="1d")`
  or the corresponding `bars:30m` / `30m` pair.
- `DatasetRequest(dataset, markets=(), assets=(), start=None, end=None,
  interval=None)` can request one market without an asset filter. `assets=()`
  does **not** mean zero securities. Honor the real declared date range and
  market; do not substitute today's snapshot, a hard-coded ticker or checker
  data. Always qualify symbols, e.g. `600000.SH` and `000001.SZ`.
- Use `schema_for(dataset).required_columns()`, `.optional_columns`,
  `.primary_key` and `empty_frame(dataset).schema`. If the upstream mapping
  or permission is unknown, ask for the contract instead of guessing.
- When zero rows match, first verify the requested feed, market, date range
  and identifier format. Do not repeat identical checks without new evidence.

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
