"""Run the data wind tunnel across two isolated, budgeted child processes.

Provider code is user/AI supplied, so no long-lived or short-lived caller should
import it by default: a hang, a ``sys.exit()`` or a runaway allocation must not
take the CLI, the web service or the workbench down with it.

FR-6005 (AC-6006) splits the tunnel into two processes with disjoint duties:

* **Produce child** imports the provider, runs the static scan, and writes one
  bounded data file per complete request.  It never imports the sample reader
  or the comparison modules, and it writes only to the artefact locations the
  parent allocates.
* **Compare child** reads those parent-allocated files and the bundled samples
  and runs L1/L2/L3.  It never imports any provider module, and it reads only
  the paths the parent passes (never a provider-supplied path).

The parent describes every complete request (dataset + market + interval +
start + end), allocates a portable, unique file name per request, verifies the
produced set is exactly complete with matching metadata and within the total
byte/row budget, then passes the child's report through.  The parent never
reads samples or compares frames.  This is application-level separation of
duties, not an OS security sandbox (D-50).
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quantide.data.datasets.provider_env import apply_environment, missing_environment_error
from quantide.service.process_runner import (
    CANCELLED,
    FAILED,
    MEMORY,
    SUCCEEDED,
    TIMEOUT,
    isolated_cwd,
    run_isolated,
)
from quantide.service.provider_request_plan import (
    _canonical_request,
    _requests_from_scope,
    _run_scope,
    portable_filename,
    request_digest,
    request_identity,
    request_key,
)

if TYPE_CHECKING:
    import polars as pl

    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.schema import DatasetId

DEFAULT_TIMEOUT_SECONDS = 60.0
SMALL_INPUT_TIMEOUT_SECONDS = 5.0
DISCOVERY_TIMEOUT_SECONDS = 30.0
SYNC_TIMEOUT_SECONDS = 150.0
DEFAULT_MEMORY_BYTES = 512 * 1024 * 1024
#: The comparison child only reads local samples and the produced frames.
COMPARISON_TIMEOUT_SECONDS = 60.0
COMPARISON_MEMORY_BYTES = 512 * 1024 * 1024
#: Total bytes of produced data the compare child will accept across all shards.
MAX_TOTAL_OUTPUT_BYTES = 64 * 1024 * 1024
#: Total rows the compare child will accept across all shards.
MAX_TOTAL_OUTPUT_ROWS = 5_000_000
#: Per-file ceiling mirrors ``process_runner._MAX_RESULT_BYTES`` intent.
MAX_SHARD_BYTES = 64 * 1024 * 1024

#: A request is (dataset, market, interval, start, end).  The window is part of
#: the identity: two legal declarations of the same dataset/market/interval over
#: different windows are two requests, not one.
RequestSpec = dict[str, Any]


@dataclass(frozen=True)
class IsolatedOutcome:
    """What the child returned, or why it could not finish."""

    status: str
    value: dict[str, Any] | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == SUCCEEDED and self.value is not None


def scrub_environment() -> None:
    """Drop sample-naming variables and leave the sample-path env unreadable."""
    for key in list(os.environ):
        if "SAMPLE" in key.upper():
            os.environ.pop(key, None)


def _prepare_child(payload: dict[str, Any]) -> None:
    """Scrub sample env and bind the caller's profile (the child cannot inherit it)."""
    from quantide.config.paths import set_app_config_dir_override

    scrub_environment()
    if config_home := str(payload.get("config_home") or "").strip():
        set_app_config_dir_override(config_home)


# ---------------------------------------------------------------------------
# Produce child: import the provider, write one file per parent-allocated plan.
# ---------------------------------------------------------------------------


def _resolve_child_provider(provider_id_or_path: str, directory: str | None) -> Any:
    """Resolve the provider in the produce child without importing samples."""
    from quantide.data.datasets.discovery import discover_providers, load_provider
    from quantide.data.datasets.registry import source_hash_for

    candidate = Path(str(provider_id_or_path)).expanduser()
    if candidate.suffix == ".py":
        path = candidate.resolve()
        return load_provider(path, source_hash_for(path))
    return discover_providers(directory).get(provider_id_or_path)


def _apply_child_provider_env(payload: dict[str, Any], provider: Any) -> None:
    """Inject only the credentials the resolved provider declared in its contract."""
    values = payload.pop("provider_env", None)
    apply_environment(values, allowed=getattr(provider, "env_requirements", ()) or ())


def _mount_provider_private_site(provider: str) -> None:
    """Mount one provider's private site-packages in this isolated child."""
    from quantide.data.datasets.provider_envs import mount_child_provider_site

    mount_child_provider_site(provider)


def _write_one_shard(provider: Any, spec: RequestSpec, target: Path) -> dict[str, Any]:
    """Read one parent-planned request and write its bounded parquet to ``target``."""
    from quantide.data.datasets.schema import empty_frame
    from quantide.service.provider_request_plan import shard_request

    request = shard_request(spec)
    try:
        frame = provider.ports().read(request)
    except Exception as exc:  # provider crash becomes classified data
        return {
            "status": "error",
            "code": "worker_error",
            "message": f"{type(exc).__name__}: {exc}",
        }
    if frame is None:
        frame = empty_frame(spec["dataset"])
    frame.write_parquet(target)
    size = target.stat().st_size
    if size > MAX_SHARD_BYTES:
        return {
            "status": "error",
            "code": "budget_exceeded",
            "message": f"单个产出分片 {target.name} 为 {size} 字节，超过上限 {MAX_SHARD_BYTES}",
        }
    return {"status": "ok", "rows": frame.height, "bytes": size}


def _produce_inside(payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve, scan and produce shards; the body runs in the child's scratch cwd."""
    from quantide.data.datasets.discovery import provider_metadata
    from quantide.data.datasets.static_scan import scan_file

    provider = _resolve_child_provider(payload["provider"], payload.get("directory"))
    if provider is None:
        return {
            "status": "error",
            "code": "invalid_request",
            "message": f"找不到 Provider：{payload['provider']}",
        }
    meta = provider_metadata(provider).as_dict()
    _apply_child_provider_env(payload, provider)
    if (blocked := missing_environment_error(provider, meta)) is not None:
        return blocked
    from quantide.data.datasets.ports import effective_capabilities

    effective = effective_capabilities(provider.capabilities, provider.unavailable_reasons)
    # Static scan (Step 1) still runs first; a hit refuses before any data.
    scan = scan_file(provider.path)
    if not scan.ok:
        first = scan.findings[0]
        return {
            "status": "static_fail",
            "provider_id": provider.provider_id,
            "metadata": meta,
            "findings": [item.as_dict() for item in scan.findings],
            "message": f"{first.code}: {first.message}",
        }
    # The child writes into the parent-allocated directory only, using the shared
    # portable file name for each complete request.  The parent independently
    # re-derives the same plan and rejects any path mismatch before the compare
    # read is authorised, so the provider never chooses a read location.
    out_dir = Path(payload["out_dir"])
    written: list[dict[str, Any]] = []
    for spec in _requests_from_scope(effective, payload.get("scope")):
        target = out_dir / portable_filename(spec)
        result = _write_one_shard(provider, spec, target)
        if result["status"] != "ok":
            return result
        written.append(
            {
                "key": request_key(spec),
                "request": spec,
                "path": str(target),
                "rows": result["rows"],
                "bytes": result["bytes"],
            }
        )
    return {
        "status": "produced",
        "provider_id": provider.provider_id,
        "metadata": meta,
        "shards": written,
    }


def _write_boundary_record(payload: dict[str, Any]) -> None:
    """Write this child's module boundary and PID if the caller asked for it.

    Used by acceptance tests to prove the produce/compare duties import disjoint
    module sets inside the *real* spawned process, not a same-interpreter diff.
    """
    path = str(payload.get("boundary_record") or "").strip()
    if not path:
        return
    import json as _json
    import sys

    record = {
        "pid": os.getpid(),
        "has_samples": "quantide.data.datasets.samples" in sys.modules,
        "has_compare": "quantide.data.datasets.compare" in sys.modules,
        "has_provider": any(name.startswith("quantide_provider_") for name in sys.modules),
    }
    with open(path, "w", encoding="utf-8") as handle:
        _json.dump(record, handle)


def _produce_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import the provider, run the static scan, and write parent-allocated files.

    This child imports discovery/registry/static_scan/ports/schema only.  It
    must never import ``samples`` or ``compare``; the process boundary test
    records the module set after it returns.
    """
    _prepare_child(payload)
    _mount_provider_private_site(payload["provider"])
    with isolated_cwd():
        result = _produce_inside(payload)
    _write_boundary_record(payload)
    return result


# ---------------------------------------------------------------------------
# Compare child: read parent-allocated frames + samples, run L1/L2/L3.
# ---------------------------------------------------------------------------


def _load_shards(
    shards: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Load every parent-allocated shard, enforcing the total byte/row budgets."""
    import polars as pl

    loaded: dict[str, pl.DataFrame] = {}
    total_bytes = 0
    total_rows = 0
    for shard in shards:
        frame = pl.read_parquet(shard["path"])
        total_rows += frame.height
        total_bytes += int(shard.get("bytes") or 0)
        if total_rows > MAX_TOTAL_OUTPUT_ROWS:
            return {}, {
                "status": "error",
                "code": "budget_exceeded",
                "message": "产出总行数超过上限",
            }
        if total_bytes > MAX_TOTAL_OUTPUT_BYTES:
            return {}, {
                "status": "error",
                "code": "budget_exceeded",
                "message": "产出总字节超过上限",
            }
        loaded[shard["key"]] = frame
    return loaded, None


def _evaluate_one_shard(
    shard: dict[str, Any],
    frame: Any,
    provider_id: str,
    manifest: Any,
    sample_frames: dict[DatasetId, pl.DataFrame],
    unavailable_reasons: dict[str, str] | None = None,
) -> tuple[list[Any], Any, Any]:
    """Evaluate L1/L2/L3 for one shard; return its checks, coverage and first diff."""
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import evaluate_provider
    from quantide.service.provider_request_plan import shard_request

    request = shard_request(shard["request"])
    capability = DatasetCapability(
        dataset=request.dataset,
        markets=request.markets,
        interval=request.interval,
        start=request.start,
        end=request.end,
    )
    reasons = unavailable_reasons or {}
    checks, coverage, difference = evaluate_provider(
        provider_id=provider_id,
        capability=capability,
        request=request,
        read=lambda _req, _f=frame: _f,
        samples=manifest,
        sample_frames=sample_frames,
        unavailable_reason=reasons.get(request.dataset),
    )
    return list(checks), coverage, difference


@dataclass
class _Comparison:
    """Accumulated per-shard comparison results."""

    checks: list[Any]
    coverages: list[Any]
    first: Any
    declared: set[str]
    captured: dict[str, list[Any]]


def _evaluate_shards(
    shards: list[dict[str, Any]],
    loaded: dict[str, Any],
    provider_id: str,
    manifest: Any,
    sample_frames: dict[DatasetId, pl.DataFrame],
    unavailable_reasons: dict[str, str] | None = None,
) -> _Comparison:
    """Run L1/L2/L3 per shard; return the accumulated checks/coverage/first diff."""
    acc = _Comparison(
        checks=[],
        coverages=[],
        first=None,
        declared=set(),
        captured={"bars:1d": [], "bars:30m": []},
    )
    for shard in shards:
        dataset = shard["request"]["dataset"]
        acc.declared.add(dataset)
        frame = loaded[shard["key"]]
        if dataset in acc.captured and not frame.is_empty():
            acc.captured[dataset].append(frame)
        cap_checks, coverage, difference = _evaluate_one_shard(
            shard, frame, provider_id, manifest, sample_frames, unavailable_reasons
        )
        acc.checks.extend(cap_checks)
        acc.coverages.append(coverage)
        if difference is not None and acc.first is None:
            acc.first = difference
    return acc


def _append_minute_check(
    checks: list[Any], declared: set[str], captured: dict[str, list[Any]]
) -> None:
    """Append the 30m-vs-1d consistency check when both datasets were captured."""
    if {"bars:1d", "bars:30m"} <= declared and captured["bars:1d"] and captured["bars:30m"]:
        import polars as pl

        from quantide.data.datasets.wind_tunnel import evaluate_minute_daily_check

        daily_df = pl.concat(captured["bars:1d"], how="diagonal_relaxed")
        minute_df = pl.concat(captured["bars:30m"], how="diagonal_relaxed")
        checks.append(evaluate_minute_daily_check(daily_df, minute_df))


def _compare_setup(
    payload: dict[str, Any],
) -> tuple[str, tuple[DatasetCapability, ...], Any, str]:
    """Load manifest and rebuild capabilities + fingerprint in the compare child."""
    from quantide.data.datasets.discovery import capability_from_payload
    from quantide.data.datasets.samples import load_manifest
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION, provider_fingerprint

    metadata = dict(payload.get("metadata") or {})
    provider_id = str(payload.get("provider_id") or metadata.get("provider_id") or "")
    capabilities = tuple(
        capability
        for entry in metadata.get("capabilities") or []
        if (capability := capability_from_payload(entry)) is not None
    )
    manifest = load_manifest()
    fingerprint = provider_fingerprint(
        source_hash=str(metadata.get("source_hash") or ""),
        capabilities=capabilities,
        sample_version=manifest.sample_version,
        sample_digest=manifest.sample_digest,
        checker_version=CHECKER_VERSION,
    )
    return provider_id, capabilities, manifest, fingerprint


def _compare_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Read parent-allocated shards and the bundled samples, then run the tunnel.

    This child imports samples/compare/wind_tunnel only.  It never imports a
    provider module; the process boundary test records the module set.  It also
    composes the final report so all sample reads and fingerprinting stay here,
    never in the parent.
    """
    _prepare_child(payload)
    provider_id, capabilities, manifest, fingerprint = _compare_setup(payload)
    result = _compare_inside(payload, provider_id, capabilities, manifest, fingerprint)
    _write_boundary_record(payload)
    return result


def _unavailable_reasons(payload: dict[str, Any]) -> dict[str, str]:
    metadata = payload.get("metadata")
    raw = metadata.get("unavailable_reasons") if isinstance(metadata, dict) else None
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _compare_inside(
    payload: dict[str, Any],
    provider_id: str,
    capabilities: tuple[Any, ...],
    manifest: Any,
    fingerprint: str,
) -> dict[str, Any]:
    """Run the comparison body once the compare child's setup is done."""
    from quantide.data.datasets.samples import read_sample
    from quantide.data.datasets.schema import ALL_DATASETS
    from quantide.data.datasets.wind_tunnel import compose_verdict

    static_fail = payload.get("static_fail")
    if static_fail:
        return _static_report(provider_id, capabilities, fingerprint, manifest, static_fail)

    sample_frames = {dataset: read_sample(dataset) for dataset in ALL_DATASETS}
    loaded, problem = _load_shards(payload["shards"])
    if problem is not None:
        return problem
    acc = _evaluate_shards(
        payload["shards"],
        loaded,
        provider_id,
        manifest,
        sample_frames,
        _unavailable_reasons(payload),
    )
    _append_minute_check(acc.checks, acc.declared, acc.captured)

    from quantide.service.provider_service import _merge_coverage

    merged = _merge_coverage(acc.coverages)
    return _report_payload(
        provider_id,
        compose_verdict(acc.checks),
        fingerprint,
        manifest,
        merged,
        acc.checks,
        acc.first,
    )


def _static_report(
    provider_id: str,
    capabilities: tuple[DatasetCapability, ...],
    fingerprint: str,
    manifest: Any,
    static_fail: dict[str, Any],
) -> dict[str, Any]:
    """Build the single L0.static FAIL report for a Step-1 refusal."""
    from quantide.data.datasets.wind_tunnel import (
        CoverageReport,
        Status,
        WindTunnelCheck,
        compose_verdict,
    )

    first_dataset: DatasetId = capabilities[0].dataset if capabilities else "bars:1d"
    check = WindTunnelCheck(
        check_id="L0.static",
        layer="L1",
        dataset=first_dataset,
        required=True,
        status=Status.FAIL,
        message=str(static_fail.get("message") or "static scan failed"),
        details={"findings": static_fail.get("findings") or []},
    )
    return _report_payload(
        provider_id,
        compose_verdict([check]),
        fingerprint,
        manifest,
        CoverageReport(),
        [check],
        None,
    )


def _report_payload(
    provider_id: str,
    verdict: Any,
    fingerprint: str,
    manifest: Any,
    coverage: Any,
    checks: list[Any],
    first: Any,
) -> dict[str, Any]:
    """Assemble the report dict the parent passes through unchanged."""
    import datetime as dt

    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION

    digest = hashlib.sha256(
        f"{provider_id}:{fingerprint}:{dt.datetime.now(dt.UTC).isoformat()}".encode()
    ).hexdigest()
    from quantide.data.datasets.wind_tunnel import st_evidence_verified

    st_verified = st_evidence_verified(checks)
    return {
        "status": "compared",
        "report": {
            "run_id": f"provider-{digest[:16]}",
            "provider_id": provider_id,
            "status": verdict,
            "fingerprint": fingerprint,
            "sample_version": manifest.sample_version,
            "checker_version": CHECKER_VERSION,
            "coverage": coverage.as_dict(),
            "checks": [item.as_dict() for item in checks],
            "first_difference": first.as_dict() if first is not None else None,
            "generated_at": dt.datetime.now(dt.UTC).isoformat(),
            "st_verified": st_verified,
        },
    }


# ---------------------------------------------------------------------------
# Parent-side request plan, verification and orchestration.
# ---------------------------------------------------------------------------


def _plan_requests(
    metadata: dict[str, Any],
    work_dir: Path,
    scope_payload: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """List every complete request the parent expects, with a portable target path.

    The parent — not the provider — decides the artefact names, so the compare
    child only ever reads paths the parent allocated.  The window and sample
    assets are part of the identity, so two legal declarations over different
    windows (or sample asset sets) get two keys.
    """
    from quantide.data.datasets.ports import effective_capabilities

    capabilities = [
        capability
        for entry in metadata.get("capabilities") or []
        if (capability := _capability_from(entry)) is not None
    ]
    raw_reasons = metadata.get("unavailable_reasons")
    reasons = raw_reasons if isinstance(raw_reasons, dict) else {}
    capabilities = list(effective_capabilities(capabilities, reasons))
    plan: list[dict[str, Any]] = []
    for spec in _requests_from_scope(capabilities, scope_payload):
        plan.append(
            {
                "key": request_key(spec),
                "request": spec,
                "path": str(work_dir / portable_filename(spec)),
            }
        )
    return plan


def _capability_from(entry: Any) -> Any:
    from quantide.data.datasets.discovery import capability_from_payload

    return capability_from_payload(entry)


def _verify_plan(plan: list[dict[str, Any]], produced: list[dict[str, Any]]) -> str | None:
    """Return a stable non-PASS diagnostic unless the produced set is exactly the plan."""
    want = [item["key"] for item in plan]
    got = [item["key"] for item in produced]
    if len(got) != len(set(got)):
        return "产出分片存在重复请求键，不能记 PASS"
    missing = sorted(set(want) - set(got))
    if missing:
        return f"产出缺少请求键：{', '.join(missing)}，不能记 PASS"
    unexpected = sorted(set(got) - set(want))
    if unexpected:
        return f"产出包含未预期请求键：{', '.join(unexpected)}，不能记 PASS"
    return _verify_artifacts(plan, produced)


def _verify_artifacts(plan: list[dict[str, Any]], produced: list[dict[str, Any]]) -> str | None:
    """Check metadata, on-disk artefact and total byte/row budget per the plan."""
    by_key = {item["key"]: item for item in produced}
    total_bytes = 0
    total_rows = 0
    for planned in plan:
        got = by_key[planned["key"]]
        if _canonical_request(dict(got.get("request") or {})) != _canonical_request(
            planned["request"]
        ):
            return f"产出请求元数据不匹配：{planned['key']}，不能记 PASS"
        if str(got.get("path")) != str(planned["path"]):
            return f"产出工件位置与父端分配不一致：{planned['key']}，不能记 PASS"
        path = Path(got["path"])
        if not path.is_file():
            return f"产出工件缺失：{path.name}，不能记 PASS"
        size = path.stat().st_size
        if size != int(got.get("bytes") or -1):
            return f"产出工件大小与报告不一致：{path.name}，不能记 PASS"
        total_bytes += size
        total_rows += int(got.get("rows") or 0)
    if total_rows > MAX_TOTAL_OUTPUT_ROWS:
        return "产出总行数超过上限"
    if total_bytes > MAX_TOTAL_OUTPUT_BYTES:
        return "产出总字节超过上限"
    return None


def _payload(
    provider: str | None, directory: str | Path | None, *, with_env: bool = True
) -> dict[str, Any]:
    from quantide.config.paths import get_app_config_dir

    payload: dict[str, Any] = {
        "provider": provider,
        "directory": None if directory is None else str(Path(directory).expanduser().absolute()),
        "config_home": str(Path(get_app_config_dir()).expanduser().absolute()),
    }
    if with_env:
        from quantide.config.settings import provider_environment

        payload["provider_env"] = provider_environment()
    return payload


def _finish(outcome: Any) -> IsolatedOutcome:
    """Convert a process outcome, keeping budget and cancellation distinct."""
    if outcome.status == SUCCEEDED and isinstance(outcome.value, dict):
        return IsolatedOutcome(SUCCEEDED, value=outcome.value)
    if outcome.status in {TIMEOUT, MEMORY, CANCELLED}:
        return IsolatedOutcome(outcome.status, error=str(outcome.error or ""))
    return IsolatedOutcome(FAILED, error=str(outcome.error or outcome.status))


def _run_produce(
    provider: str,
    *,
    directory: str | Path | None,
    out_dir: str,
    timeout: float,
    memory_bytes: int | None,
    cancel: Any,
    boundary_record: str | None = None,
    scope_payload: dict[str, Any] | None = None,
) -> IsolatedOutcome:
    payload = {**_payload(provider, directory), "out_dir": out_dir, "scope": scope_payload}
    if boundary_record:
        payload["boundary_record"] = boundary_record
    return _finish(
        run_isolated(
            _produce_child, payload, timeout=timeout, memory_bytes=memory_bytes, cancel=cancel
        )
    )


def _run_compare(
    *,
    metadata: dict[str, Any],
    provider_id: str,
    shards: list[dict[str, Any]] | None,
    static_fail: dict[str, Any] | None,
    cancel: Any,
    boundary_record: str | None = None,
) -> IsolatedOutcome:
    payload = {
        **_payload(None, None, with_env=False),
        "provider_id": provider_id,
        "metadata": metadata,
        "shards": shards or [],
        "static_fail": static_fail,
    }
    if boundary_record:
        payload["boundary_record"] = boundary_record
    return _finish(
        run_isolated(
            _compare_child,
            payload,
            timeout=COMPARISON_TIMEOUT_SECONDS,
            memory_bytes=COMPARISON_MEMORY_BYTES,
            cancel=cancel,
        )
    )


def run_provider_check(
    provider: str,
    *,
    directory: str | Path | None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
    boundary_record: dict[str, str] | None = None,
) -> IsolatedOutcome:
    """Run one provider's wind tunnel across produce + compare child processes.

    The parent plans every complete request (dataset/market/interval/window),
    allocates a portable unique file per request, asks the produce child to write
    exactly those files, verifies the set is complete with matching metadata and
    on-disk artefacts within the total budget, then asks the compare child to
    read those parent-allocated paths.  Either child importing the other's duty
    is prevented by construction, not convention.

    ``boundary_record`` is a test-only diagnostic: ``{"produce": path, "compare":
    path}`` makes each real child write its own module set and PID when it
    finishes, so the process boundary is observed inside the spawned process.
    """
    produce_record = (boundary_record or {}).get("produce")
    compare_record = (boundary_record or {}).get("compare")
    work_dir = Path(tempfile.mkdtemp(prefix="quantide-tunnel-"))
    try:
        scoped = _run_scope(cancel)
        if not scoped.ok:
            return scoped
        scope_payload = dict((scoped.value or {}).get("scope") or {})
        produced = _run_produce(
            provider,
            directory=directory,
            out_dir=str(work_dir),
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
            boundary_record=produce_record,
            scope_payload=scope_payload,
        )
        if not produced.ok:
            return produced
        return _finish_check(
            dict(produced.value or {}),
            work_dir,
            cancel=cancel,
            compare_record=compare_record,
            scope_payload=scope_payload,
        )
    finally:
        import shutil

        shutil.rmtree(work_dir, ignore_errors=True)


def _finish_check(
    body: dict[str, Any],
    work_dir: Path,
    *,
    cancel: Any,
    compare_record: str | None,
    scope_payload: dict[str, Any] | None = None,
) -> IsolatedOutcome:
    """Verify the produced plan and run the compare child, or return a non-PASS."""
    metadata = dict(body.get("metadata") or {})
    provider_id = str(body.get("provider_id") or metadata.get("provider_id") or "")

    if body.get("status") == "static_fail":
        compared = _run_compare(
            metadata=metadata,
            provider_id=provider_id,
            shards=None,
            static_fail={
                "message": body.get("message"),
                "findings": body.get("findings") or [],
            },
            cancel=cancel,
            boundary_record=compare_record,
        )
        return _with_metadata(compared, metadata)
    if body.get("status") == "error":
        return IsolatedOutcome(SUCCEEDED, value=body)

    plan = _plan_requests(metadata, work_dir, scope_payload)
    shards = list(body.get("shards") or [])
    problem = _verify_plan(plan, shards)
    if problem is not None:
        return IsolatedOutcome(FAILED, error=problem)

    # Only the parent-allocated paths authorise the compare read: rebuild the
    # compare shards from the plan, never from provider-supplied locations.
    compared = _run_compare(
        metadata=metadata,
        provider_id=provider_id,
        shards=_verified_shards(plan, shards),
        static_fail=None,
        cancel=cancel,
        boundary_record=compare_record,
    )
    return _with_metadata(compared, metadata)


def _verified_shards(
    plan: list[dict[str, Any]], produced: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Rebuild the compare shards from the plan, using parent-allocated paths only."""
    by_key = {item["key"]: item for item in produced}
    return [
        {
            "key": planned["key"],
            "request": planned["request"],
            "path": planned["path"],
            "rows": int(by_key[planned["key"]].get("rows") or 0),
            "bytes": int(by_key[planned["key"]].get("bytes") or 0),
        }
        for planned in plan
    ]


def _with_metadata(outcome: IsolatedOutcome, metadata: dict[str, Any]) -> IsolatedOutcome:
    """Carry the produce child's executable-free metadata alongside the report.

    ``provider_service._isolated_check`` reads ``payload["metadata"]`` from the
    compare child's value; the compare child never imports the provider, so the
    parent merges the metadata the produce child already returned.
    """
    if not outcome.ok or outcome.value is None:
        return outcome
    value = dict(outcome.value)
    value["metadata"] = metadata
    return IsolatedOutcome(SUCCEEDED, value=value)


def run_provider_discovery(
    directory: str | Path,
    *,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Discover provider declarations in a child process.

    The parent receives plain metadata only; a hanging or crashing provider
    cannot execute in the web process or take the page down with it.
    """
    return _finish(
        run_isolated(
            _discovery_child,
            _payload(None, directory, with_env=False),
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
        )
    )


def run_provider_sync(
    provider: str,
    *,
    directory: str | Path | None,
    data_home: str | Path | None,
    start: str | None = None,
    end: str | None = None,
    datasets: list[str] | None = None,
    markets: list[str] | None = None,
    assets: list[str] | None = None,
    timeout: float = SYNC_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Run one gated provider sync in a controlled child process.

    The parent never imports the provider or reads its data. It passes the
    resolved config/data homes plus the already-supported filters, and receives
    either a serialised ``SyncPlan`` or a classified refusal. The child checks
    registration, the current fingerprint and the enable keys before writing,
    so a failed child cannot report a false success.
    """
    payload = {
        **_payload(provider, directory),
        "data_home": None if data_home is None else str(data_home),
        "start": start,
        "end": end,
        "datasets": list(datasets or []),
        "markets": list(markets or []),
        "assets": list(assets or []),
    }
    return _finish(
        run_isolated(
            _sync_child,
            payload,
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
        )
    )


def _discovery_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import every provider file in the child and return executable-free metadata."""
    from quantide.data.datasets.discovery import (
        ProviderMetadataDiscovery,
        discover_providers,
    )

    _prepare_child(payload)
    with isolated_cwd():
        discovery = discover_providers(payload["directory"])
        return ProviderMetadataDiscovery.from_discovery(discovery).as_dict()


def _bind_data_home(value: Any) -> str:
    """Point the child at the caller's resolved data home before user code runs."""
    text = str(value or "").strip()
    if text:
        os.environ["QUANTIDE_DATA_HOME"] = text
    return text


def _prepare_sync_env(payload: dict[str, Any]) -> dict[str, Any] | None:
    from quantide.data.datasets.discovery import provider_metadata

    provider = _resolve_child_provider(payload["provider"], payload.get("directory"))
    if provider is None:
        return None
    _apply_child_provider_env(payload, provider)
    return missing_environment_error(provider, provider_metadata(provider).as_dict())


def _sync_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import the provider, run the gated sync and return a plain plan.

    The child verifies registration, current fingerprint and enable keys; the
    parent receives only the serialised ``SyncPlan`` or a classified refusal.
    """
    from quantide.data.datasets.registry import ProviderRegistryError
    from quantide.service.provider_sync import SyncRefused, sync_provider

    _prepare_child(payload)
    _mount_provider_private_site(payload["provider"])
    if (blocked := _prepare_sync_env(payload)) is not None:
        return blocked
    data_home = _bind_data_home(payload.get("data_home"))
    with isolated_cwd():
        try:
            plan = sync_provider(
                payload["provider"],
                start=payload.get("start"),
                end=payload.get("end"),
                datasets=payload.get("datasets") or None,
                markets=payload.get("markets") or None,
                assets=payload.get("assets") or None,
                directory=payload.get("directory"),
                home=data_home or None,
            )
        except SyncRefused as exc:
            return {"status": "refused", "code": "sync_refused", "message": str(exc)}
        except ProviderRegistryError as exc:
            return {"status": "error", "code": "invalid_request", "message": str(exc)}
        except (ValueError, OSError) as exc:
            return {"status": "error", "code": "invalid_request", "message": str(exc)}
        return {"status": "plan", "plan": plan.as_dict()}


__all__ = [
    "COMPARISON_MEMORY_BYTES",
    "COMPARISON_TIMEOUT_SECONDS",
    "DEFAULT_MEMORY_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DISCOVERY_TIMEOUT_SECONDS",
    "IsolatedOutcome",
    "MAX_TOTAL_OUTPUT_BYTES",
    "MAX_TOTAL_OUTPUT_ROWS",
    "SMALL_INPUT_TIMEOUT_SECONDS",
    "SYNC_TIMEOUT_SECONDS",
    "portable_filename",
    "request_digest",
    "request_identity",
    "request_key",
    "run_provider_check",
    "run_provider_discovery",
    "run_provider_sync",
    "scrub_environment",
]
