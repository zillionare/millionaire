# AC-5222 round 8: web process provider isolation

Date: 2026-11-25

## Delivered

- Added executable-free `ProviderMetadata` and `ProviderMetadataDiscovery`
  shapes in `quantide/data/datasets/discovery.py`. Metadata carries only ids,
  display names, versions, source hashes, capabilities, env-requirement names
  and allowed-host names; `from_payload` revalidates dataset ids and skip
  reasons and never reconstructs a callable. Unknown or malformed payload
  entries become empty metadata or an `ImportError` skip, never a PASS.
- Added `run_provider_discovery` to `quantide/service/provider_runner.py`. It
  runs `discover_providers` in a `process_runner.run_isolated` child with the
  existing timeout, memory, cancellation and structured timeout/memory/failure
  outcomes. The child receives the caller's app config directory explicitly
  (the in-process override is not inherited across spawn), scrubs
  sample-naming environment variables and runs from a scratch working
  directory; existing path, host, key, sample and static-scan checks are
  unchanged.
- Split the web path before any discovery: `list_providers_isolated()` scans
  only file names in the parent, then asks the child for metadata; an empty
  directory skips the child, and a timeout/crash becomes a `DiscoveryFailed`
  skip diagnostic that the page still renders. Every listing re-discovers, so
  a source or manifest edit is visible on the next refresh; there is no
  cross-request metadata cache.
- `check_provider(..., isolated=True)` now resolves a provider id or `.py` path
  first and dispatches `run_provider_check` directly. The parent performs no
  `discover_providers` / `exec_module`, so a caller that only wants the
  isolated path never imports user code.
- `quantide/web/pages/provider_panel.py` now calls
  `list_providers_isolated()`. Enable/replace continues to call the shared
  `provider_service.enable`, which now runs `_require_current_pass`: the stored
  status must be PASS, the source file must exist, and the live source hash and
  sample version must still match the record. STALE, UNVERIFIED, FAIL,
  INCONCLUSIVE and deleted sources are refused for both the web POST and the
  CLI, with the diagnostic preserved.
- Updated `docs/data-providers.md` to state that the web page lists through the
  isolated discovery path and shares the registry gate with the CLI.
- Added `tests/e2e/web/test_provider_web_isolation.py`; updated
  `tests/unit/quantide/web/test_provider_panel.py` to use real provider files
  and current hashes, including a STALE rejection case; added a CLI
  `provider enable` STALE-rejection regression to
  `tests/unit/quantide/data/datasets/test_provider_cli.py`.

## Evidence

- `tests/e2e/web/test_provider_web_isolation.py`: 4 passed.
  - `test_page_discovers_in_a_child_and_shows_real_states` writes provider
    modules that record `os.getpid()` at import. A real HTTP GET of
    `/system/datasource/` returns 200 with
    `data-provider-status="PASS"`, `"STALE"` and `"UNVERIFIED"` for three
    different providers; a fourth file that raises at import appears as a skip
    diagnostic (`broken_st.py`, `boom at import`) without breaking the page.
    Each marker PID differs from the test process, and no
    `quantide_provider_*` module appears in the parent `sys.modules`.
  - `test_enable_and_replace_share_the_cli_registry` enables `first_st`
    through the real web POST, replaces it with `second_st` through
    `millionaire provider enable`, reads `registry.json`, and confirms the same
    `st_status|SH|-` key plus `enable_history.previous=first_st` /
    `replaced_by=second_st`. A web enable of an UNVERIFIED provider renders
    `启用失败` and leaves `second_st` enabled; a web enable of a source-edited
    PASS provider renders `已过期`, and the same CLI enable of that provider
    also exits non-zero, both leaving `second_st` enabled.
  - `test_isolated_check_does_not_import_in_the_parent` calls
    `check_provider("pause_st", isolated=True)` and asserts PASS, a marker PID
    different from the parent, and no provider module in the parent
    `sys.modules`.
  - `test_discovery_child_failure_is_a_diagnostic` forces a timeout outcome and
    confirms the listing contains no providers and a `DiscoveryFailed` skip
    with the timeout detail, rather than an empty success.
- Direct probe (temporary test under `/private/tmp`, outside the checkout):
  `parent_pid=47165`, two consecutive listing runs imported the provider in
  child PIDs `[47167, 47177]`, `parent_modules=[]`. A separate probe with an
  isolated check and an empty-frame provider showed `parent_pid=47086`, the
  check marker PID `47101`, and `parent_modules=[]`; the check returned
  `INCONCLUSIVE` because the probe's `read` returned an empty table, not
  because isolation failed. Earlier session probe: parent `44148`, listing
  child `44150`, isolated check child `44155`, no `quantide_provider_*` in the
  parent.
- Targeted Provider and data-source HTTP suite:
  `tests/unit/quantide/data/datasets`,
  `tests/unit/quantide/web/test_provider_panel.py`,
  the four `test_v0204_*datasource*` files,
  `tests/unit/quantide/service/test_ai_provider_tools.py`,
  `tests/e2e/web/test_provider_web_isolation.py`,
  `tests/e2e/web/test_system_settings_flow.py` and
  `tests/e2e/test_v05_provider_workshop.py`: **282 passed, 7 deselected**.
  The CLI STALE-enable regression and the isolation e2e alone: **21 passed**.
  After the discovery payload refactor, the affected subset: **228 passed**.
- `python -m scripts.check_quality`: PASS (Ruff, cognitive complexity,
  duplication/size, web payload). `mypy quantide`: PASS, 477 source files.
  `python -m scripts.artifact_paths --check-layout`: PASS.
  `git diff --check`: PASS. Targeted Ruff and mypy on the changed provider
  files: PASS. `mkdocs build --strict` (artifact site dir): PASS.
- First source modification: approximately `2026-11-25T17:21+09:00`. First
  targeted self-test: approximately `17:22` (46 passed, 1 failed in the
  provider-panel registry fixture); after that fixture was corrected, the
  Provider/registry/panel subset passed 48 tests. Final verification:
  `17:33`–`17:44` (+09:00).

## Remaining boundary

- The CLI `provider list`, `provider check` and `provider register` commands
  still discover/import providers in the short-lived CLI process. `provider
  sync` also calls `provider_sync.discover_providers` in-process. These are
  separate entry points from the long-lived web process and were left as-is
  for this round; moving them behind the same child runner is a follow-up, so
  AC-5222's web boundary is delivered but the whole data-provider FR is not
  claimed as fully isolated.
- The AI workshop's check/register/sync tools already execute in
  `ai_tool_support.run_process` children; they were kept there and not wrapped
  in a second nested isolation layer.
- A separate PID is resource and exception isolation, not an OS-level security
  sandbox: the child still runs as the same user and is not seccomp/container
  confined. No real internet provider, production profile, credential or live
  order path was exercised. Sample data remains a correctness fixture, not a
  market-data distribution.
- No commit, staging, push, tag, release, merge or deployment was performed;
  all temporary profiles and probe files are outside the checkout.

## Files

- `quantide/data/datasets/discovery.py`
- `quantide/service/provider_runner.py`
- `quantide/service/provider_service.py`
- `quantide/web/pages/provider_panel.py`
- `quantide/service/provider_cli.py` (unchanged entry, documented above)
- `tests/e2e/web/test_provider_web_isolation.py`
- `tests/unit/quantide/web/test_provider_panel.py`
- `tests/unit/quantide/data/datasets/test_provider_cli.py`
- `docs/data-providers.md`
