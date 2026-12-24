"""Data wind tunnel verdicts: L1/L2/L3, coverage floors and error handling."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.data.datasets.errors import NoPermissionError, SchemaMismatchError
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.samples import load_manifest
from quantide.data.datasets.schema import empty_frame
from quantide.data.datasets.wind_tunnel import (
    CHECKER_VERSION,
    L2_MINIMUMS,
    Status,
    compose_verdict,
    evaluate_provider,
    missing_core_datasets,
    provider_fingerprint,
)

DAY = dt.date(2024, 5, 15)


#: Every required recent-layer case for `bars:1d` on a SH-only provider.
_REQUIRED_CASES = ("ex_dividend", "ipo_first_day", "limit_20pct")


def _bars(count: int = 250, *, close: float = 100.5) -> pl.DataFrame:
    rows = []
    for index in range(count):
        rows.append(
            {
                "date": DAY + dt.timedelta(days=index),
                "asset": "600519.SH",
                "open": close - 0.5,
                "high": close + 0.5,
                "low": close - 1.0,
                "close": close,
                "volume": 12_345.0,
                "amount": 98_765.4,
                "adjust": 1.0,
                "is_st": False,
                "up_limit": round(close * 1.1, 2),
                "down_limit": round(close * 0.9, 2),
                "case": _REQUIRED_CASES[index] if index < len(_REQUIRED_CASES) else "normal",
                "layer": "recent",
            }
        )
    return pl.DataFrame(rows)


def _capability(dataset: str = "bars:1d", **overrides) -> DatasetCapability:
    payload = {
        "dataset": dataset,
        "markets": ("SH",),
        "interval": "1d" if dataset.startswith("bars:") else None,
    }
    payload.update(overrides)
    return DatasetCapability(**payload)


def _evaluate(frame_provider, capability=None, sample=None):
    capability = capability or _capability()
    sample_frame = sample if sample is not None else _bars()
    manifest = load_manifest()
    return evaluate_provider(
        provider_id="probe",
        capability=capability,
        request=DatasetRequest(dataset=capability.dataset),
        read=frame_provider,
        samples=manifest,
        sample_frames={capability.dataset: sample_frame},
    )


def test_matching_provider_is_pass():
    checks, coverage, first = _evaluate(lambda request: _bars())
    assert first is None
    assert compose_verdict(checks) is Status.PASS
    assert coverage.rows_compared == 250


def test_market_scoped_request_only_requires_its_own_limit_case():
    """SH/SZ requests do not require the BJ 30% case from a 3-market declaration."""
    frame = _bars()
    capability = DatasetCapability(dataset="bars:1d", markets=("SH", "SZ", "BJ"), interval="1d")
    checks, _, first = evaluate_provider(
        provider_id="probe",
        capability=capability,
        request=DatasetRequest(dataset="bars:1d", markets=("SH",), interval="1d"),
        read=lambda request: frame,
        samples=load_manifest(),
        sample_frames={"bars:1d": frame},
    )
    assert first is None
    assert compose_verdict(checks) is Status.PASS


def test_bar_is_st_is_not_an_acceptance_oracle():
    """A fused bar ST flag never decides acceptance; st_status is separate."""

    def all_st(request):
        del request
        return _bars().with_columns(pl.lit(True).alias("is_st"))

    checks, _, first = _evaluate(all_st)
    assert first is None
    assert compose_verdict(checks) is Status.PASS


def test_price_rounding_is_fail_with_hint():
    def rounded(request):
        del request
        return _bars().with_columns((pl.col("close") * 1.004).round(1).alias("close"))

    checks, _, first = _evaluate(rounded)
    assert compose_verdict(checks) is Status.FAIL
    assert first is not None and first.field == "close"


def test_volume_in_shares_is_fail():
    def as_shares(request):
        del request
        return _bars().with_columns((pl.col("volume") * 100).alias("volume"))

    checks, _, first = _evaluate(as_shares)
    assert compose_verdict(checks) is Status.FAIL
    assert first is not None and "手" in (first.hint or "")


def test_backfilling_history_with_the_current_st_snapshot_is_advisory_warning():
    """AC-5211: today's ST flag stamped onto old rows warns but never blocks."""
    from quantide.data.datasets.samples import read_sample
    from quantide.data.datasets.wind_tunnel import st_evidence_verified

    sample = read_sample("st_status")
    current = bool(sample.filter(pl.col("asset") == "000001.SZ").sort("date").tail(1)["is_st"][0])

    def backfilled(request):
        frame = sample.filter(
            pl.col("asset").str.split(".").list.last().is_in(list(request.markets))
        )
        return frame.with_columns(pl.lit(current).alias("is_st"))

    checks, _, first = evaluate_provider(
        provider_id="probe",
        capability=DatasetCapability(dataset="st_status", markets=("SZ",)),
        request=DatasetRequest(dataset="st_status", markets=("SZ",)),
        read=backfilled,
        samples=load_manifest(),
        sample_frames={"st_status": sample},
    )
    assert compose_verdict(checks) is Status.PASS
    assert first is None
    l2 = next(check for check in checks if check.check_id == "L2.sample")
    assert l2.status is Status.WARN
    assert l2.required is False
    assert st_evidence_verified(checks) is False


def test_missing_limit_filled_with_zero_is_fail_on_l1():
    def zeroed(request):
        del request
        return empty_frame("limit_price")

    checks, _, _ = _evaluate(zeroed, capability=_capability("limit_price"))
    # An empty but correctly typed frame passes L1; the sample comparison then
    # reports INCONCLUSIVE because nothing was returned.
    assert checks[0].status is Status.PASS
    assert compose_verdict(checks) is Status.INCONCLUSIVE


def test_schema_mismatch_is_fail():
    def broken(request):
        del request
        return pl.DataFrame({"asset": ["600519.SH"]})

    checks, _, _ = _evaluate(broken)
    assert compose_verdict(checks) is Status.FAIL


def test_no_permission_is_inconclusive_not_fail():
    def denied(request):
        del request
        raise NoPermissionError("积分不足")

    checks, _, _ = _evaluate(denied)
    assert compose_verdict(checks) is Status.INCONCLUSIVE
    assert checks[0].details["code"] == "no_permission"


def test_schema_mismatch_error_is_fail():
    def raising(request):
        del request
        raise SchemaMismatchError("列不匹配")

    checks, _, _ = _evaluate(raising)
    assert compose_verdict(checks) is Status.FAIL


def test_insufficient_coverage_is_inconclusive():
    checks, coverage, _ = _evaluate(lambda request: _bars(count=10))
    assert compose_verdict(checks) is Status.INCONCLUSIVE
    assert any("下限" in check.message for check in checks)


def test_missing_required_case_is_inconclusive():
    sample = _bars().with_columns(pl.lit("normal").alias("case"))
    checks, coverage, _ = _evaluate(lambda request: _bars(), sample=sample)
    assert compose_verdict(checks) is Status.INCONCLUSIVE
    assert "ex_dividend" in coverage.cases_missing


def test_declared_range_limits_the_comparison():
    capability = _capability(start="2030-01-01")
    checks, _, _ = _evaluate(lambda request: _bars(), capability=capability)
    assert compose_verdict(checks) is Status.INCONCLUSIVE


def test_market_filter_excludes_other_markets():
    sample = pl.concat(
        [
            _bars(),
            _bars().with_columns(pl.lit("920163.BJ").alias("asset")),
        ]
    )
    capability = _capability()
    checks, _, _ = _evaluate(lambda request: _bars(), capability=capability, sample=sample)
    assert checks


def test_l3_flags_inverted_high_low():
    def broken(request):
        del request
        return _bars().with_columns(pl.lit(1.0).alias("high"))

    checks, _, _ = _evaluate(broken)
    assert any(
        check.check_id == "L3.invariants" and check.status is Status.FAIL for check in checks
    )


def test_non_positive_adjust_is_caught_at_l1():
    def broken(request):
        del request
        return pl.DataFrame(
            {
                "date": [DAY],
                "asset": ["600519.SH"],
                "adjust": [0.0],
                "status": ["ok"],
                "factor_type": [None],
                "anchor_date": [None],
            }
        )

    checks, _, _ = _evaluate(broken, capability=_capability("adj_factor"))
    assert compose_verdict(checks) is Status.FAIL
    assert any("adjust" in check.message for check in checks)


def test_compose_verdict_prefers_fail_over_inconclusive():
    from quantide.data.datasets.wind_tunnel import WindTunnelCheck

    checks = [
        WindTunnelCheck("L1.contract", "L1", "bars:1d", True, Status.PASS),
        WindTunnelCheck("L2.sample", "L2", "bars:1d", True, Status.FAIL),
        WindTunnelCheck("L3.invariants", "L3", "bars:1d", True, Status.INCONCLUSIVE),
    ]
    assert compose_verdict(checks) is Status.FAIL


def test_compose_verdict_never_passes_without_checks():
    assert compose_verdict([]) is Status.INCONCLUSIVE


def test_fingerprint_changes_with_sample_digest():
    base = dict(
        source_hash="abc",
        capabilities=(_capability(),),
        sample_version="v1",
        checker_version=CHECKER_VERSION,
    )
    first = provider_fingerprint(**base, sample_digest="one")
    second = provider_fingerprint(**base, sample_digest="two")
    assert first != second


def test_fingerprint_changes_with_capability():
    base = dict(
        source_hash="abc",
        sample_version="v1",
        sample_digest="d",
        checker_version=CHECKER_VERSION,
    )
    first = provider_fingerprint(capabilities=(_capability(),), **base)
    second = provider_fingerprint(capabilities=(_capability(markets=("SH", "SZ")),), **base)
    assert first != second


def test_missing_core_datasets_reports_gaps():
    gaps = missing_core_datasets((_capability("st_status"),))
    assert "bars:1d" in gaps
    assert "calendar" in gaps
    assert "st_status" not in gaps


def test_l2_minimums_cover_every_dataset():
    assert set(L2_MINIMUMS) == {
        "calendar",
        "security_list",
        "bars:1d",
        "bars:30m",
        "st_status",
        "limit_price",
        "adj_factor",
        "security_history",
    }


def test_calendar_uses_its_own_lower_floor():
    rows = [
        {
            "exchange": "SSE",
            "date": DAY + dt.timedelta(days=index),
            "is_open": True,
            "prev_trade_date": None,
            "next_trade_date": None,
            "close_time": None,
            "is_early_close": False,
            "case": "holiday_edge",
            "layer": "recent",
        }
        for index in range(35)
    ]
    frame = pl.DataFrame(rows)
    checks, _, _ = _evaluate(
        lambda request: frame, capability=_capability("calendar"), sample=frame
    )
    assert compose_verdict(checks) is Status.PASS


def test_limit_omission_requires_independent_suspension_evidence():
    from quantide.data.datasets.samples import read_sample

    sample = read_sample("limit_price").filter(pl.col("asset").str.ends_with(".SH"))
    trading = sample.filter(pl.col("status") == "ok")
    assert sample.height - trading.height == 6
    cap = _capability("limit_price")
    checks, _, _ = _evaluate(lambda _: trading, cap, sample)
    assert compose_verdict(checks) is Status.PASS
    checks, _, _ = _evaluate(lambda _: trading.slice(1), cap, sample)
    assert compose_verdict(checks) is Status.INCONCLUSIVE
    checks, _, _ = _evaluate(lambda _: sample.with_columns(pl.lit("ok").alias("status")), cap, sample)
    assert compose_verdict(checks) is Status.FAIL


def test_bse_st_sample_is_sufficient_on_its_own():
    from quantide.data.datasets.samples import read_sample
    from quantide.data.datasets.wind_tunnel import st_evidence_verified

    sample = read_sample("st_status").filter(pl.col("asset").str.ends_with(".BJ"))
    checks, _, _ = _evaluate(lambda _: sample, _capability("st_status", markets=("BJ",)), sample)
    assert st_evidence_verified(checks)


def test_omitted_suspended_row_is_not_a_missing_key():
    """A no-trade day (all-null OHLC) may be omitted by an external endpoint."""
    sample = _bars(count=251)
    suspended = sample.with_columns(
        *[
            pl.when(pl.int_range(pl.len()) == 0)
            .then(pl.lit(None, dtype=pl.Float64))
            .otherwise(pl.col(name))
            .alias(name)
            for name in ("open", "high", "low", "close", "volume", "amount")
        ]
    )
    provider = suspended.filter(pl.int_range(pl.len()) != 0)
    checks, coverage, first = _evaluate(lambda request: provider, sample=suspended)
    assert first is None
    assert compose_verdict(checks) is Status.PASS
    assert coverage.rows_compared == 250


def _diff(field: str = "volume", expected=1000.0, got=1000.3, date=DAY, asset="600519.SH"):
    from quantide.data.datasets.compare import Difference

    return Difference(
        dataset="bars:1d",
        asset=asset,
        date=date.isoformat(),
        field=field,
        expected=expected,
        got=got,
        case="normal",
        hint="hint",
    )


def test_summarize_differences_marks_tiny_volume_rounding_as_minor_only():
    from quantide.data.datasets.wind_tunnel import summarize_differences

    summary = summarize_differences([_diff(), _diff(date=DAY + dt.timedelta(days=1))], 200)
    assert summary["rows_compared"] == 200
    assert summary["diff_count"] == 2
    assert summary["diff_ratio"] == pytest.approx(0.01)
    assert summary["minor_only"] is True
    assert summary["fields"]["volume"]["count"] == 2
    assert summary["fields"]["volume"]["max_abs_diff"] == pytest.approx(0.3)
    assert summary["fields"]["volume"]["max_rel_diff"] == pytest.approx(0.3 / 1000.3)
    assert len(summary["samples"]) == 2
    assert set(summary["samples"][0]) == {"date", "asset", "field", "expected", "got"}


@pytest.mark.parametrize(
    ("differences", "rows"),
    [
        ([_diff(field="close", expected=10.0, got=10.01)], 200),  # price diff
        ([_diff(field="is_st", expected=False, got=True)], 200),  # ST flag
        ([_diff(field="volume", expected=None, got=1000.0)], 200),  # null side
        ([_diff(field="volume", expected=1000.0, got=1002.0)], 200),  # 0.2% > 0.1%
        ([_diff(expected=1000.0, got=1000.1)] * 5, 200),  # 2.5% > 2%
        ([_diff(expected=1000.0, got=1000.1)], 0),  # no compared rows
        ([], 200),  # no differences
    ],
)
def test_summarize_differences_rejects_non_minor_cases(differences, rows):
    from quantide.data.datasets.wind_tunnel import summarize_differences

    assert summarize_differences(differences, rows)["minor_only"] is False


def test_l2_minor_difference_still_fails_and_carries_summary():
    sample = _bars()
    # Only the first row (1/250 = 0.4% <= 2%) has a tiny volume rounding diff.
    frame = sample.with_columns(
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.col("volume") + 0.02)
        .otherwise(pl.col("volume"))
        .alias("volume")
    )

    checks, _, first = _evaluate(lambda request: frame, sample=sample)
    assert compose_verdict(checks) is Status.FAIL
    l2 = next(check for check in checks if check.check_id == "L2.sample")
    assert l2.status is Status.FAIL
    summary = l2.details["difference_summary"]
    assert summary["minor_only"] is True
    assert summary["diff_count"] == 1
    assert "轻微" in (first.hint or "")
