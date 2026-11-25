# AC-5213 round 10: CLI check/register run in the controlled child

Date: 2026-11-25

## Defect

`provider check` and `provider register` passed `isolated=False` by default (the
CLI relied on its in-process path), and `register_provider` re-discovered the
provider in the parent after the check:

- The real `millionaire provider check/register` entry imported user code,
  ran the static scan and every sample read in the CLI process. A hang or a
  runaway allocation was only bounded by the parent's own budget, and a
  provider could inspect the CLI's environment and working directory.
- The isolated check reconstructed the report with `first_difference=None`, so
  a sample mismatch lost its actionable cell and hint in any caller that used
  `isolated=True` (the web/workbench path already did).
- The child only reported `"ProviderError: ..."` as text for a classified
  refusal, so the parent could not rebuild `NotSupportedError` (exit 2) versus
  `SchemaMismatchError` (exit 3) versus a timeout/budget (exit 4).

Round 9 had already closed the current-fingerprint gate (complete declaration,
sample digest, checker version) and the lock-time source/sample re-hash. This
round moves the CLI onto the same isolated path without relaxing that gate.

## Delivered

- `quantide/service/provider_service.py`
  - `check_provider(..., isolated=True)` is now the default for every caller;
    `isolated=False` remains only for a caller that is already inside its own
    controlled worker (the workbench), avoiding a nested child.
  - `_check_in_process` is the tunnel itself and returns `(outcome, provider)`;
    only the child or an existing worker calls it.
  - `_isolated_check` resolves the child's scan target without importing or
    discovering anything in the parent, consumes the child's plain report and
    metadata, and rebuilds the `ProviderMetadata` for registration.
  - `register_provider(..., isolated=True)` consumes the child's metadata
    (`source_hash`, complete capabilities, version, path) instead of
    re-discovering in the parent. It still calls `sample_gate()` and
    re-fingerprints before writing, and `record_check(source_path=...,
    expect_current_sample=True)` re-hashes the source and samples under the
    registry lock. A `ProviderRegistryError` from that lock (source/samples
    moved after the run) is surfaced as a classified `ProviderError`/exit 4,
    not as a generic argument error, and nothing is written.
  - `_child_error()` rebuilds the exception class from the child's
    `diagnostics[].code`, so `not_supported` keeps exit 2, `schema_mismatch`
    keeps exit 3 and budget/timeout/crash stay exit 4; `invalid_request`
    (missing provider, invalid path) stays a `ValueError`/exit 2.
  - `_outcome_from_report()` round-trips `first_difference` field by field
    (`Difference(dataset, asset, date, field, expected, got, case, hint)`);
    no more empty placeholder diagnostics.
  - `register_provider` refuses a child payload without verifiable metadata
    (missing capabilities, source hash or path) before touching the registry.
- `quantide/service/provider_cli.py`
  - `check_command` / `register_command` pass `isolated=True` explicitly; the
    existing `--json` envelopes and exit codes are unchanged.
- `quantide/service/provider_runner.py`
  - `_child` returns `{"status": "report", "report": ..., "metadata": ...}` or
    a structured `{"status": "error", "code": ..., "message": ...}`; only plain
    data crosses the process boundary. Module docstring now states that no
    caller imports user code by default.
- `quantide/service/ai_provider_tools.py`
  - `_register_worker` passes `isolated=False` because it is already the
    controlled worker; no nested child was added.
- `quantide/data/datasets/discovery.py`
  - `ProviderMetadata.from_payload()` exposes the inverse of `as_dict()` for
    the parent-side rebuild.
- `docs/data-providers.md`
  - Documents that `check`/`register` default to the controlled child, that
    the lock-time source/sample re-verification still applies, and that this is
    process isolation rather than an OS sandbox.

## Evidence

- `tests/unit/quantide/data/datasets/test_provider_cli.py` (30 passed). New
  cases:
  - a provider that writes `os.getpid()` at import: the real `cli.main`
    `provider check` and `provider register` write the **child** PID and leave
    `sys.modules` free of `quantide_provider_pid_st_*` in the parent;
  - a direct `.py` path target is resolved for the child the same way, so a
    path invocation does not import in the CLI either;
  - a PASS register through the isolated path writes a registry record with
    `status=PASS`, `sample_digest` and `fingerprint`;
  - a non-PASS provider and a timed-out child both return exit 4 and write no
    registry file;
  - a source edit between the child run and the locked write is refused with
    exit 4 and no record;
  - a missing provider still exits 2, and the child budget case still exits 4;
  - `first_difference` round-trips through `_outcome_from_report` exactly
    (`rebuilt.report.as_dict() == child report`), including the exit code;
  - `_child_error` rebuilds `SchemaMismatchError`, `NotSupportedError`,
    `ValueError` and the generic `ProviderError` from their codes.
- `tests/e2e/test_v05_provider_workshop.py` still passes through the real CLI
  subprocess: init → check(FAIL) → register(refused) → fix → check(PASS) →
  register(PASS) → enable/sync. Since the CLI now spawns a second process, this
  also exercises the nested-child case end to end.
- Provider wind tunnel/registry/CLI/panel + web isolation + workshop + AI
  provider/studio/agent tests: 333 passed, 1 warning.

## Checks run

- `python -m pytest` on:
  `tests/unit/quantide/data/datasets`,
  `tests/unit/quantide/web/test_provider_panel.py`,
  `tests/e2e/web/test_provider_web_isolation.py`,
  `tests/e2e/test_v05_provider_workshop.py`,
  `tests/unit/quantide/service/test_ai_provider_tools.py`,
  `tests/unit/quantide/service/test_v05_ai_studio.py`,
  `tests/unit/quantide/service/test_v05_ai_agent.py` — 332 passed.
- `python -m scripts.check_quality`: lint/line width, cognitive complexity,
  duplication/size and web payload all PASS.
- `python -m mypy quantide`: 477 files, no issues.
- `python -m scripts.artifact_paths --check-layout`: passed.
- `git diff --check`: clean.
- `mkdocs build --strict`: passed (site written outside the checkout).

## Boundaries not covered

- CLI `provider list` and `provider sync` still discover/import in their own
  short-lived process; that isolation is separate scope and is not claimed
  here. Web listing/enable continue to use the isolated path.
- The child is a controlled process with scrubbed sample env, a scratch cwd,
  timeout and memory ceilings; it is **not** an OS-level sandbox, and the docs
  say so. The child stamps its own report time, so an explicit `now=` argument
  only affects the `isolated=False` (already-in-a-worker) path.
- No real network provider, production profile, credential or sample-set
  rebuild was used; every new test uses a temporary config home and the
  bundled v2 samples.
- Nothing was committed, staged, merged, pushed, tagged, published or deployed.
