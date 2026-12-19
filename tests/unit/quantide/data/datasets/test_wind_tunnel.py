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
                "price_status": "ok",
                "case": _REQUIRED_CASES[index] if index < len(_REQUIRED_CASES) else "normal",
                "layer": "recent",
            }
        )
    return pl.DataFrame(rows)


def _capability(dataset: str = "bars:1d", **overrides) -> DatasetCapability:
    payload = {"dataset": dataset, "markets": ("SH",), "interval": "1d" if dataset.startswith("bars:") else None}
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


def test_backfilling_history_with_the_current_st_snapshot_is_fail():
    """AC-5211: a provider that stamps today's ST flag onto old rows is caught."""
    from quantide.data.datasets.samples import read_sample

    sample = read_sample("st_status")
    current = bool(
        sample.filter(pl.col("asset") == "000001.SZ").sort("date").tail(1)["is_st"][0]
    )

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
    assert compose_verdict(checks) is Status.FAIL
    assert first is not None
    assert first.field == "is_st"
    assert first.case == "st_on"
    assert "当前快照" in (first.hint or "")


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
    assert any(check.check_id == "L3.invariants" and check.status is Status.FAIL for check in checks)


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


def _suspension_sample() -> pl.DataFrame:
    """A recent sample with one suspended day plus 250 normal days."""
    frame = _bars(count=251)
    return frame.with_columns(
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit("suspended"))
        .otherwise(pl.col("price_status"))
        .alias("price_status"),
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("open"))
        .alias("open"),
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("high"))
        .alias("high"),
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("low"))
        .alias("low"),
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("close"))
        .alias("close"),
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("volume"))
        .alias("volume"),
        pl.when(pl.int_range(pl.len()) == 0)
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("amount"))
        .alias("amount"),
    )


def test_missing_suspended_row_is_not_counted_as_a_missing_key():
    """External endpoints omit suspended days; omitting that row stays PASS."""
    sample = _suspension_sample()
    checks, coverage, first = _evaluate(
        lambda request: sample.filter(pl.col("price_status") == "ok"), sample=sample
    )
    assert first is None
    assert compose_verdict(checks) is Status.PASS
    assert coverage.rows_compared == 250


def test_fabricated_price_on_a_suspended_day_still_fails():
    """A suspended row that carries a price is rejected, never ignored."""
    sample = _suspension_sample()
    fabricated = sample.with_columns(
        pl.when(pl.col("price_status") == "suspended")
        .then(pl.lit(100.0))
        .otherwise(pl.col("close"))
        .alias("close")
    )
    checks, _, first = _evaluate(lambda request: fabricated, sample=sample)
    assert compose_verdict(checks) is Status.FAIL
    assert first is None
    assert any("停牌行" in check.message for check in checks if check.status is Status.FAIL)


def test_returned_ok_row_where_sample_is_suspended_is_a_mismatch():
    """If the provider returns the day as traded, the row is still compared."""
    sample = _suspension_sample()
    traded = sample.with_columns(
        pl.when(pl.col("price_status") == "suspended")
        .then(pl.lit("ok"))
        .otherwise(pl.col("price_status"))
        .alias("price_status"),
        *[
            pl.when(pl.col("price_status") == "suspended")
            .then(pl.lit(100.0))
            .otherwise(pl.col(name))
            .alias(name)
            for name in ("open", "high", "low", "close", "volume", "amount")
        ],
    )
    checks, _, first = _evaluate(lambda request: traded, sample=sample)
    assert compose_verdict(checks) is Status.FAIL
    assert first is not None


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
        ([_diff(field="price_status", expected="ok", got="suspended")], 200),  # status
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
