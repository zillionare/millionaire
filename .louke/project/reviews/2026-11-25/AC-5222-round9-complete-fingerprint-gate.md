# AC-5222 round 9: complete current-fingerprint gate

Date: 2026-11-25

## Defect

`registry.stale_record()` only compared `source_hash` and `sample_version`, but
`provider_fingerprint` also hashes the complete declared capability set, the
sample content digest and the checker version. Consequences:

- A same-version sample edit (manifest content changed, version unchanged) kept
  an old PASS valid, so `enable`, the web listing and `provider sync` still
  accepted it.
- A `CHECKER_VERSION` bump kept old PASS records valid.
- A provider whose declaration changed without a source edit (for example a
  capability read from the environment) kept its old PASS.
- A parquet whose bytes no longer matched the manifest hash was never checked
  by the gate at all: only `load_manifest()` was read.

The registry also persisted a partial capability (`dataset`, `markets`,
`interval`), so no caller could re-fingerprint a record, and `record_check` never
stored `sample_digest`.

## Delivered

- `quantide/data/datasets/ports.py`
  - `capability_payload()` is now exactly the fingerprint input shape
    (dataset, sorted markets/sec_types/fields/units, interval, start, end,
    timezone, pit) and `capability_from_payload()` is its inverse.
  - `provider_fingerprint` and both serialisation paths reuse it, so the
    persisted declaration and the hashed declaration cannot drift.
- `quantide/data/datasets/registry.py`
  - `ProviderRecord.sample_digest` persisted and parsed; `capabilities` are
    stored/loaded through the canonical payload, so a round trip reproduces the
    fingerprint.
  - `sample_gate()` verifies the samples with the existing `verify_samples()`
    contract (checksum, size budget, row counts) and returns the sample version,
    content digest and checker version, or a failure message.
  - `currentness_reason()` is the single shared verdict: it refuses records that
    lack a digest, fingerprint or declaration, compares source hash, sample
    version, sample digest and checker version, then recomputes the fingerprint
    with the current declarations. `stale_record()` is the boolean form.
  - `record_check(..., source_path=...)` re-hashes the source under the registry
    transaction lock, so a verdict produced before a source edit cannot be
    persisted afterwards.
  - `enable_provider(..., expected_fingerprint=...)` rejects a record whose
    fingerprint changed between the gate check and the locked write.
- `quantide/service/provider_service.py`
  - `_require_current_pass` returns the verified fingerprint and applies
    `currentness_reason` with the declarations discovered in the controlled
    child. There is **no** fallback to the persisted declaration: identical
    source bytes can publish different capabilities at import time, so only a
    live declaration can prove the current fingerprint. A timed-out, failed or
    empty child discovery, a missing entry for the provider id, or a reported
    source hash that differs from the file is a refusal with a diagnostic and no
    registry write. The web process still never imports provider code.
  - `register_provider` persists `sample_digest` and the checker version,
    re-fingerprints the on-disk source after the tunnel run, refuses to write if
    it changed, and passes `source_path` to close the race.
  - `_listing` computes `currentness_reason` from the child's metadata and adds
    `stale_reason`, so a digest, checker, declaration or integrity change shows
    `STALE` on the page with the reason.
- `quantide/service/provider_sync.py`
  - `_registered` applies the same `currentness_reason` with the provider's real
    declarations, so sync refuses and writes nothing on any of the four
    changes.
- `quantide/web/pages/provider_panel.py`
  - The status cell renders the stale reason under the badge
    (`data-provider-stale-reason`), so a refusal is explained without opening
    the registry.
- Docs/spec: `docs/data-providers.md` and interfaces §2.4/§2.5 now describe the
  persisted `sample_digest`, the complete declaration, and the fail-closed
  behaviour for legacy records.

## Evidence

- New `tests/unit/quantide/data/datasets/test_provider_currentness.py` (15
  passed) uses an isolated config home and a real provider file:
  - control: a current PASS enables and lists `PASS`;
  - same `sample_version`, changed `sample_digest`: listing `STALE` with
    "摘要", `enable` raises, registry `enabled`/`enable_history` unchanged;
  - changed checker version: listing `STALE` with "校验器", `enable` raises;
  - declaration changed via an environment variable with identical source
    bytes: isolated listing `STALE` with "声明能力", `enable` raises;
  - legacy record without `sample_digest`: refused with "旧格式";
  - child discovery timeout, empty payload, and a payload reporting other
    source bytes: enable refused with "无法确认"/"STALE" and the registry
    `enabled`/`enable_history` unchanged; `_declared_metadata` returning `None`
    (the removed fallback's trigger) is refused the same way and the registry
    file bytes are unchanged;
  - tampered parquet with an untouched manifest: listing `STALE` with "完整性",
    `enable` raises;
  - the same digest and integrity failures block `sync_provider` with
    `read_aux(...)` still empty;
  - `register_provider` stores the verified digest/checker/fingerprint;
  - `record_check` refuses a verdict for a source edited after the run, and
    re-verifies the sample evidence under the lock when registering.
- `tests/unit/quantide/data/datasets/test_registry.py`: fixtures now build real
  fingerprints; added same-version digest, checker version, capability change,
  legacy-record and complete-capability round-trip cases.
- `tests/unit/quantide/data/datasets/test_provider_cli.py`: added CLI
  same-version digest and checker-version STALE refusals (registry untouched),
  plus a discovery-timeout refusal that keeps `enabled` empty.
- `tests/unit/quantide/web/test_provider_panel.py`: enable uses a real provider
  module; added changed-digest refusal, stale-reason rendering and a
  discovery-timeout refusal that returns "启用失败"/"无法确认" with no registry
  or history write.
- `tests/e2e/web/test_provider_web_isolation.py`: 5 passed. Added a real HTTP
  page case where only the stored digest differs: the page shows
  `data-provider-status="STALE"` plus the reason, and the POST enable is refused
  with the registry unchanged. The existing child-process PID and
  `sys.modules` assertions still hold.

## Checks run

- Provider wind tunnel/registry/CLI/panel + web isolation + workshop: 258
  passed.
  - `tests/unit/quantide/data/datasets`
  - `tests/unit/quantide/web/test_provider_panel.py`
  - `tests/e2e/web/test_provider_web_isolation.py`
  - `tests/e2e/test_v05_provider_workshop.py`
- `python -m scripts.check_quality`: lint/line width, cognitive complexity,
  duplication/size and web payload all PASS.
- `python -m mypy quantide`: 477 files, no issues.
- `python -m scripts.artifact_paths --check-layout`: passed.
- `git diff --check`: clean.
- `mkdocs build --strict`: passed (site written outside the checkout).

## Boundaries not covered

- `provider sync`, CLI `list/check/register` still run discovery in their own
  short-lived process; the round 8 note already lists this as remaining scope.
  The gate itself is shared, so the verdict is identical.
- No real network provider, production profile, credential or sample-set
  rebuild was used; all new tests use temp config homes and the bundled v2
  samples copied to a temp directory.
- Legacy registry records are not migrated: they are reported `STALE` and need
  `provider check` + `register`. No sample version, threshold or tolerance was
  changed.
- Nothing was committed, staged, merged, pushed, tagged, published or deployed.
