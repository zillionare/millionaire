"""Release gate: require positive evidence from every shipped daily factor."""

import datetime as dt

import polars as pl
import pytest

from quantide.audit.models import AuditStatus
from quantide.factors.alpha import FEATURE_COLS
from quantide.factors.metadata import FACTOR_METADATA
from quantide.service.factor_wind_tunnel import run_factor_wind_tunnel


@pytest.fixture(scope="module")
def daily_panel():
    rows = []
    for n in range(8):
        for i in range(120):
            day = dt.date(2024, 1, 2) + dt.timedelta(days=i)
            price = 10 + n + i * 0.01 + ((i * (n + 1)) % 7) * 0.05
            volume = 1200 + (i * (n + 3)) % 101
            rows.append(
                dict(
                    asset=f"{n:06d}.SZ",
                    date=day,
                    available_at=day,
                    open=price,
                    close=price + 0.02 * (-1) ** i,
                    high=price + 0.1,
                    low=price - 0.1,
                    up_limit=price * 1.1,
                    down_limit=price * 0.9,
                    volume=volume,
                    amount=price * volume / 10,
                    adjust=1.0,
                )
            )
    return pl.DataFrame(rows)


@pytest.mark.parametrize("factor_id", FEATURE_COLS)
def test_all_daily_factors_pass_wind_tunnel(factor_id, daily_panel):
    assert set(FACTOR_METADATA) == set(FEATURE_COLS)
    report = run_factor_wind_tunnel(factor_id, frame=daily_panel, save=False).report
    assert report.status is AuditStatus.PASS, report.checks
    assert len(report.spec.truncation_points) >= 3
    assert {c.check_id for c in report.checks if c.required} == {
        "factor.schema",
        "factor.metadata",
        "factor.deterministic",
        "factor.future_invariance",
    }


def test_release_pin_must_cover_the_entire_verified_catalog(monkeypatch):
    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
    from quantide.factors.registry import factor_version
    from quantide.service import factor_qualification as qualification

    for name in (*FEATURE_COLS, *MINUTE_FACTOR_IDS):
        assert qualification.release_qualified(name, factor_version(name)), (
            name,
            qualification.factor_release_digest(),
        )
        assert not qualification.release_qualified(name, "changed")
    assert not qualification.release_qualified("user_factor", factor_version("bias_5"))
    monkeypatch.setattr(qualification, "_RELEASE_DIGEST", "obsolete")
    assert not qualification.release_qualified("bias_5", factor_version("bias_5"))
