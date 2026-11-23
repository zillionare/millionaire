"""Dataset-provider mutation cases (v0.5-002) kept out of the main catalogue.

Each case proves that one contract violation is actually detected: a NULL
filled with a default, an unconverted unit, a fingerprint blind to sample
edits, or a registration gate that lets a non-PASS provider through.
"""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path
from typing import Any

import polars as pl


def _killed(detected: bool, evidence: str, *, baseline_ok: bool = True) -> dict[str, Any]:
    return {"killed": bool(detected), "baseline_ok": bool(baseline_ok), "evidence": evidence}


def _limit_frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "up_limit": [None],
            "down_limit": [None],
            "status": ["unpublished"],
        }
    )


def case_mut_5201() -> dict[str, Any]:
    from quantide.data.datasets.validation import validate_frame

    baseline = validate_frame("limit_price", _limit_frame()) == []
    filled = _limit_frame().with_columns(
        pl.lit(0.0).alias("up_limit"), pl.lit(0.0).alias("down_limit")
    )
    mutant = validate_frame("limit_price", filled) != []
    return _killed(
        baseline and mutant,
        "NULL + unpublished passes; filling 0.0 for an unknown limit is rejected",
        baseline_ok=baseline,
    )


def case_mut_5202() -> dict[str, Any]:
    from quantide.data.datasets.validation import validate_frame

    frame = pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "adjust": [None],
            "status": ["no_permission"],
        }
    )
    baseline = validate_frame("adj_factor", frame) == []
    filled = frame.with_columns(pl.lit(1.0).alias("adjust"))
    mutant = validate_frame("adj_factor", filled) != []
    return _killed(
        baseline and mutant,
        "NULL + no_permission passes; filling 1.0 for an unknown factor is rejected",
        baseline_ok=baseline,
    )


def case_mut_5204() -> dict[str, Any]:
    from quantide.data.datasets.compare import compare_frames

    base = pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "open": [10.0],
            "high": [11.0],
            "low": [9.0],
            "close": [10.5],
            "volume": [1000.0],
            "amount": [100_000.0],
            "price_status": ["ok"],
        }
    )
    unconverted = base.with_columns((pl.col("volume") * 100).alias("volume"))
    detected = bool(compare_frames("bars:1d", base, unconverted, ["date", "asset"]))
    same = compare_frames("bars:1d", base, base, ["date", "asset"]) == []
    return _killed(
        detected and same,
        "shares-vs-lots mismatch is caught; identical frames compare clean",
        baseline_ok=same,
    )


def case_mut_5205() -> dict[str, Any]:
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.wind_tunnel import provider_fingerprint

    capability = DatasetCapability(dataset="st_status", markets=("SH",))
    capabilities = (capability,)
    with_digest = provider_fingerprint(
        source_hash="h",
        capabilities=capabilities,
        sample_version="v1",
        sample_digest="d1",
        checker_version="1.0",
    )
    other_digest = provider_fingerprint(
        source_hash="h",
        capabilities=capabilities,
        sample_version="v1",
        sample_digest="d2",
        checker_version="1.0",
    )
    return _killed(
        with_digest != other_digest,
        "changing the sample file digest changes the provider fingerprint",
        baseline_ok=bool(with_digest),
    )


def case_mut_5207() -> dict[str, Any]:
    from quantide.data.datasets.registry import ProviderRegistryError, enable_provider

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "registry.json"
        _seed_registry(path, status="INCONCLUSIVE")
        try:
            enable_provider("probe", dataset="st_status", market="SH", path=path)
        except ProviderRegistryError:
            baseline_rejects = True
        else:
            baseline_rejects = False
        _seed_registry(path, status="PASS")
        try:
            enable_provider("probe", dataset="st_status", market="SH", path=path)
        except ProviderRegistryError:
            pass_enables = False
        else:
            pass_enables = True
    return _killed(
        baseline_rejects and pass_enables,
        "enable refuses a non-PASS record and accepts a PASS record",
        baseline_ok=pass_enables,
    )


def _seed_registry(path: Path, *, status: str) -> None:
    from quantide.data.datasets.ports import DatasetCapability
    from quantide.data.datasets.registry import record_check

    record_check(
        provider_id="probe",
        version="1.0",
        source_hash="h",
        sample_version="v1",
        checker_version="1.0",
        fingerprint="fp",
        status=status,
        capabilities=(DatasetCapability(dataset="st_status", markets=("SH",)),),
        path=path,
    )


def case_mut_5208() -> dict[str, Any]:
    from quantide.data.datasets.registry import enable_key

    per_market = {enable_key("st_status", "SH"), enable_key("st_status", "SZ")}
    merged = {"st_status|SH,SZ|-"}
    return _killed(
        len(per_market) == 2 and merged != per_market,
        "single-market keys cannot collapse two markets into one owner",
        baseline_ok=True,
    )
