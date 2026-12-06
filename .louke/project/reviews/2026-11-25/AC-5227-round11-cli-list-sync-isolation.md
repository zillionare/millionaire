# AC-5227 round 11: CLI list/sync run in the controlled child

Date: 2026-11-25

## Defect

Round 10 moved `provider check` / `provider register` onto the controlled child,
but the remaining two production CLI paths still executed user code in the CLI
process:

- `provider list` called `list_providers`, which runs `discover_providers` and
  therefore **imports every provider module** in the CLI parent.
- `provider sync` called `sync_provider` in-process, so the CLI parent imported
  the provider, read its data and wrote the storage itself.

That left `FR-5203(4)` / `AC-5227` only partly satisfied: the documented
"Provider 代码不得在 Web 主进程直接执行" boundary held for the web, check and
register, but not for the two remaining CLI verbs. A hang or runaway allocation
in a provider could still take the CLI down, and a provider could inspect the
CLI process environment during discovery or sync.

## Delivered

- `quantide/service/provider_runner.py`
  - Added `SYNC_TIMEOUT_SECONDS` and `run_provider_sync(...)`: it runs
    `_sync_child` through the existing `run_isolated`, passing the resolved
    absolute config directory, the resolved data home, the already-supported
    `--start/--end/--dataset/--market` filters and the timeout/memory budget.
  - `_sync_child` binds the caller's config/data homes before importing, then
    calls the existing `sync_provider` (no copied business logic) and returns
    either `{"status": "plan", "plan": ...}` or a classified
    `refused`/`error` payload. The child, not the parent, performs the
    registration, current-fingerprint and enable-key checks and the writes.
  - `_finish` is the single outcome conversion and now keeps `timeout`,
    `memory`, `cancelled` and `failed` distinct for check, discovery and sync,
    so no path can report a killed child as success.
  - `_payload` makes the config directory absolute; the sync payload also
    carries the absolute data home.
- `quantide/service/provider_sync.py`
  - `SyncOutcome` (status + optional plan + error) keeps the unfinished states
    separate; `sync_provider_isolated(...)` calls `run_provider_sync`, rebuilds
    the plan from plain strings/counts, and maps `refused`/`invalid_request`
    back onto the existing `SyncRefused`/`ProviderRegistryError` types.
  - `_plan_from_payload` rebuilds only `DatasetId`/market pairs, refusal dicts
    and `SyncResult` counts. No executable object is ever deserialised.
  - The in-process `sync_provider` is unchanged and still used by the AI
    workshop worker (which is already a controlled child), so there is no
    nested child there.
- `quantide/service/provider_cli.py`
  - `list_command` uses `list_providers_isolated` and surfaces a child
    `DiscoveryFailed` as a `DISCOVERY_FAILED` diagnostic with exit `4`; a
    failure is never rendered as an empty "no providers" success.
  - `sync_command` uses `sync_provider_isolated`, passing
    `normalize_data_home(None)` (the same resolution the writer would use, made
    absolute). It keeps the existing envelope/exit codes for `not_enabled`
    (PARTIAL/2), unregistered or non-current PASS (`SYNC_REFUSED`/4) and
    invalid request (`INVALID_REQUEST`/2). Unfinished children map to
    `SYNC_TIMEOUT` / `SYNC_MEMORY` / `SYNC_CANCELLED` / `SYNC_FAILED` with exit
    `4`, and the message states that already-written slices remain and a rerun
    is an idempotent overwrite rather than a whole-dataset rollback.
- `docs/data-providers.md`
  - Documents the isolated `list` diagnostic, the isolated `sync` boundary, the
    resolved config/data homes, the distinct unfinished-child diagnostics and
    the honest partial-write/rerun semantics. It repeats that this is process
    isolation, not an OS sandbox.

## Evidence

`tests/unit/quantide/data/datasets/test_provider_cli.py` (43 passed). New cases:

- `provider list` with a provider that writes `os.getpid()` at import: the
  listing shows it, the marker holds the **child** PID, and the parent's
  `sys.modules` has no `quantide_provider_pid_st_*`.
- A discovery child timeout returns exit `4`, `ok=false`,
  `status=INCONCLUSIVE`, empty `providers` and a `DISCOVERY_FAILED` diagnostic
  carrying the budget detail.
- `provider sync` after a real isolated register + enable: the marker is cleared
  after `enable`, then the sync recreates it with a **different** PID, the
  parent `sys.modules` stays clean, and `read_aux` contains both SH and SZ rows
  under the isolated data home.
- Only the owned key is written: `SH` rows exist, `SZ` is refused with
  `not_enabled`, `status=PARTIAL`, exit `2`.
- A source edit after registration refuses sync with `SYNC_REFUSED`/`4` and
  leaves `read_aux` empty.
- Parametrised `timeout`/`memory`/`cancelled`/`failed` child outcomes each map to
  their own diagnostic, exit `4`, empty `data`, and a message that mentions the
  idempotent-rerun/partial-write caveat.
- A missing provider returns `INVALID_REQUEST`/`2`; an invalid `--start` returns
  `INVALID_REQUEST`/`2` and writes nothing.
- The supported `--market` filter crosses the boundary: only the requested
  slice is allowed and only its rows are written.
- An unregistered provider is refused with `SYNC_REFUSED`/`4` ("尚未注册") and
  writes nothing, even when a key was already enabled.

Broader run:

- Provider wind tunnel/registry/CLI/sync + web panel + web isolation + workshop
  + AI provider/studio/agent: 346 passed, 1 warning.
- `tests/e2e/test_v05_provider_workshop.py` still passes the full
  `init → check(FAIL) → register(refused) → fix → check(PASS) → register →
  enable → sync → list(STALE)` journey through real CLI subprocesses; the sync
  step now exercises a CLI process spawning the sync child.

## Checks run

- `python -m pytest tests/unit/quantide/data/datasets/test_provider_cli.py`:
  43 passed.
- Manual real-CLI smoke outside the checkout (temp config/data homes, runner
  subprocess): `list` showed the provider with the marker PID from the child;
  `register`/`enable`/`sync` wrote 185 rows to `data/aux/st_status`; the sync
  child rewrote the marker with its own PID; `--market SH` produced
  `allowed=["st_status|SH"]` only.
- `python -m scripts.check_quality`: lint/line width, cognitive complexity,
  duplication/size and web payload all PASS.
- `python -m mypy quantide`: 477 files, no issues.
- `python -m scripts.artifact_paths --check-layout`: passed.
- `git diff --check`: clean.
- `mkdocs build --strict`: passed (site written outside the checkout).

## Boundaries not covered

- The child is a controlled process with scrubbed sample env, a scratch cwd,
  timeout and memory ceilings, not an OS-level sandbox.
- If a sync child is terminated after some owned slices were written, those
  partitions remain. The CLI reports the failure honestly and a rerun is an
  idempotent overwrite; it does **not** claim a cross-dataset rollback.
- No real network provider, production profile, credential or sample-set
  rebuild was used. All new tests use temporary config/data homes and the
  bundled v2 samples.
- `provider init/enable` already used the isolated discovery path; no data
  readiness, real-vendor or strategy scope was added.
- Nothing was committed, staged, merged, pushed, tagged, published or deployed.
