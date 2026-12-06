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


def case_mut_5301() -> dict[str, Any]:
    """Prove the T+1 label rejects the intraday round trip."""
    import datetime as dt

    import polars as pl

    from quantide.strategies.example._ml_intraday_labels import compute_minute_labels

    tz = dt.timezone(dt.timedelta(hours=8))
    day1 = dt.date(2024, 5, 15)
    day2 = dt.date(2024, 5, 16)
    slots = [dt.time(10, 0), dt.time(10, 30), dt.time(15, 0)]
    rows = [
        {"date": dt.datetime.combine(day1, slot, tzinfo=tz), "asset": "A", "open": price}
        for slot, price in zip(slots, [10.0, 10.1, 10.8], strict=True)
    ] + [{"date": dt.datetime.combine(day2, dt.time(10, 0), tzinfo=tz), "asset": "A", "open": 11.0}]
    labels = compute_minute_labels(pl.DataFrame(rows))
    first = labels.sort("date").row(0, named=True)
    t_plus_one = 11.0 / 10.1 - 1.0
    intraday = 10.8 / 10.1 - 1.0
    return _killed(
        first["label"] == t_plus_one and first["label"] != intraday,
        "label uses the next-day first open, not the same-day round trip",
        baseline_ok=first["label"] == t_plus_one,
    )


def case_mut_5302() -> dict[str, Any]:
    """Prove a same-day lot is not sellable at the fill time."""
    import datetime as dt

    from quantide.strategies.example._ml_intraday_labels import (
        available_to_sell,
        sell_is_legal,
    )

    tz = dt.timezone(dt.timedelta(hours=8))
    position = {"shares": 100, "bought_on": dt.date(2024, 5, 15)}
    same_day = dt.datetime.combine(dt.date(2024, 5, 15), dt.time(15, 0), tzinfo=tz)
    next_day = dt.datetime.combine(dt.date(2024, 5, 16), dt.time(10, 0), tzinfo=tz)
    return _killed(
        available_to_sell(position, fill_time=same_day) == 0
        and not sell_is_legal(position=position, sell_shares=100, fill_time=same_day)
        and sell_is_legal(position=position, sell_shares=100, fill_time=next_day),
        "same-day lot blocked, next-day lot allowed at fill time",
        baseline_ok=True,
    )


def case_mut_5306() -> dict[str, Any]:
    """Prove the simulation gate rejects every non-PASS badge."""
    from quantide.service.strategy_wind_tunnel import (
        SimulationGateError,
        Status,
        require_paper_eligible,
    )

    blocked = []
    for badge in (Status.FAIL, Status.INCONCLUSIVE, Status.STALE, Status.UNVERIFIED):
        try:
            require_paper_eligible("probe", badge)
        except SimulationGateError:
            blocked.append(badge)
    allowed = True
    try:
        require_paper_eligible("probe", Status.PASS)
    except SimulationGateError:
        allowed = False
    return _killed(
        len(blocked) == 4 and allowed,
        "only PASS clears the simulation gate; FAIL/INCONCLUSIVE/STALE/UNVERIFIED do not",
        baseline_ok=allowed,
    )


def case_mut_5307() -> dict[str, Any]:
    """Prove a missing exit bar yields null, not a carried-forward label."""
    import datetime as dt

    import polars as pl

    from quantide.strategies.example._ml_intraday_labels import compute_minute_labels

    tz = dt.timezone(dt.timedelta(hours=8))
    day1 = dt.date(2024, 5, 15)
    day2 = dt.date(2024, 5, 16)
    rows = [
        {"date": dt.datetime.combine(day1, dt.time(10, 0), tzinfo=tz), "asset": "A", "open": 10.0},
        {"date": dt.datetime.combine(day1, dt.time(10, 30), tzinfo=tz), "asset": "A", "open": 10.1},
        {"date": dt.datetime.combine(day2, dt.time(10, 0), tzinfo=tz), "asset": "A", "open": 11.0},
    ]
    labels = compute_minute_labels(pl.DataFrame(rows))
    last_day = labels.filter(pl.col("signal_day") == day2)
    return _killed(
        last_day["label"].null_count() == last_day.height,
        "signals with no exit day are null, not carried forward",
        baseline_ok=last_day.height > 0,
    )
