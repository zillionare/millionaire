"""Request identity, portable artefact names and sample-scope request planning.

Kept separate from ``provider_runner`` so every request planning rule is shared
by the parent plan verification and the produce child's shard loop without
importing sample readers into the parent process.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from quantide.service.provider_runner import IsolatedOutcome

#: A request is (dataset, market, interval, start, end, assets).
RequestSpec = dict[str, Any]

#: Anything that is not an ASCII letter/digit is replaced in the readable part
#: of a file name.  ``:`` is invalid on Windows, so it must never appear.
_UNSAFE = re.compile(r"[^A-Za-z0-9]+")


def request_identity(
    dataset: str,
    market: str | None,
    interval: str | None,
    start: str | None,
    end: str | None,
    assets: tuple[str, ...] | list[str] | None = (),
) -> dict[str, Any]:
    """Return the canonical identity of one complete provider request."""
    return {
        "dataset": dataset,
        "market": market,
        "interval": interval,
        "start": start,
        "end": end,
        "assets": list(assets or ()),
    }


def _canonical_request(spec: RequestSpec) -> dict[str, Any]:
    """Normalise a request spec across JSON round-trips (tuples become lists)."""
    return {
        "dataset": spec.get("dataset"),
        "market": spec.get("market"),
        "interval": spec.get("interval"),
        "start": spec.get("start"),
        "end": spec.get("end"),
        "assets": list(spec.get("assets") or ()),
    }


def shard_request(spec: RequestSpec) -> Any:
    """Build the DatasetRequest for one parent-planned request spec."""
    from quantide.data.datasets.ports import DatasetRequest

    return DatasetRequest(
        dataset=spec["dataset"],
        markets=(spec["market"],) if spec.get("market") else (),
        assets=tuple(spec.get("assets") or ()),
        start=spec.get("start"),
        end=spec.get("end"),
        interval=spec.get("interval"),
    )


def request_digest(spec: RequestSpec) -> str:
    """Stable digest over the full request identity (window and assets included)."""
    canonical = json.dumps(
        _canonical_request(spec), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def request_key(spec: RequestSpec) -> str:
    """Build a stable key for one complete request (dataset/market/interval/window)."""
    return request_digest(spec)


def portable_filename(spec: RequestSpec) -> str:
    """Allocate a Windows-safe, unique file name for one request.

    The readable stem strips ``:`` and other non-alphanumerics (so ``bars:1d``
    becomes ``bars_1d``); the digest disambiguates windows and guarantees the
    name is unique and portable across filesystems.
    """
    dataset = _UNSAFE.sub("_", str(spec["dataset"])).strip("_") or "dataset"
    market = _UNSAFE.sub("_", str(spec.get("market") or "all")).strip("_") or "all"
    interval = _UNSAFE.sub("_", str(spec.get("interval") or "na")).strip("_") or "na"
    return f"{dataset}_{market}_{interval}__{request_digest(spec)}.parquet"


def _resolve_capability(item: Any) -> Any:
    from quantide.data.datasets.ports import capability_from_payload

    if hasattr(item, "normalized_markets"):
        return item
    return capability_from_payload(item)


def _spec_for_request(capability: Any, request: Any) -> RequestSpec:
    market = request.markets[0] if request.markets else None
    return request_identity(
        capability.dataset,
        market,
        request.interval,
        request.start,
        request.end,
        tuple(request.assets),
    )


def _scoped_specs(capability: Any, frames: dict[Any, Any]) -> list[RequestSpec]:
    from quantide.data.datasets.scope import requests_for

    return [_spec_for_request(capability, request) for request in requests_for(capability, frames)]


def _declared_specs(capability: Any) -> list[RequestSpec]:
    markets = tuple(sorted(capability.normalized_markets())) or (None,)
    return [
        request_identity(
            capability.dataset,
            market,
            capability.interval,
            capability.start,
            capability.end,
        )
        for market in markets
    ]


def _requests_from_scope(
    capabilities: tuple[Any, ...] | list[Any], scope_payload: dict[str, Any] | None
) -> list[RequestSpec]:
    """Plan one complete request per declared market using sample scope facts.

    ``scope_payload`` is serialised scope-only sample columns produced by the
    scope child (dates/assets, never compared values).  Without it the plan
    falls back to the declared capability markets/windows with ``assets=()``.
    """
    from quantide.data.datasets.scope import scope_frames_from_rows

    frames: dict[Any, Any] | None = (
        scope_frames_from_rows(scope_payload) if scope_payload is not None else None
    )
    specs: list[RequestSpec] = []
    for item in capabilities:
        capability = _resolve_capability(item)
        if capability is None:
            continue
        specs.extend(
            _scoped_specs(capability, frames) if frames is not None else _declared_specs(capability)
        )
    return specs


def _scope_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Read only sample scope columns (dates/assets/types) for request planning.

    This child imports the sample reader but never a provider module; it returns
    plain JSON rows so neither the parent nor the produce child touches sample
    frames or compared values.
    """
    from quantide.data.datasets.samples import read_sample
    from quantide.data.datasets.schema import ALL_DATASETS
    from quantide.data.datasets.scope import scope_payload_rows
    from quantide.service.process_runner import isolated_cwd
    from quantide.service.provider_runner import _prepare_child

    _prepare_child(payload)
    with isolated_cwd():
        rows = {dataset: scope_payload_rows(read_sample(dataset)) for dataset in ALL_DATASETS}
    return {"status": "scope", "scope": rows}


def _run_scope(cancel: Any) -> IsolatedOutcome:
    from quantide.service.process_runner import run_isolated
    from quantide.service.provider_runner import (
        COMPARISON_MEMORY_BYTES,
        COMPARISON_TIMEOUT_SECONDS,
        _finish,
        _payload,
    )

    return _finish(
        run_isolated(
            _scope_child,
            _payload(None, None),
            timeout=COMPARISON_TIMEOUT_SECONDS,
            memory_bytes=COMPARISON_MEMORY_BYTES,
            cancel=cancel,
        )
    )


def _write_boundary_record(payload: dict[str, Any]) -> None:
    """Write this child's module boundary and PID if the caller asked for it.

    Used by acceptance tests to prove the produce/compare duties import disjoint
    module sets inside the *real* spawned process, not a same-interpreter diff.
    """
    path = str(payload.get("boundary_record") or "").strip()
    if not path:
        return
    import json as _json
    import os
    import sys

    record = {
        "pid": os.getpid(),
        "has_samples": "quantide.data.datasets.samples" in sys.modules,
        "has_compare": "quantide.data.datasets.compare" in sys.modules,
        "has_provider": any(name.startswith("quantide_provider_") for name in sys.modules),
    }
    with open(path, "w", encoding="utf-8") as handle:
        _json.dump(record, handle)
