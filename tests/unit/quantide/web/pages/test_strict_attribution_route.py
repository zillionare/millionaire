"""FR-6003 #3: a completed strict CLI ablation is readable from the report route.

The strict runner attaches its verified ``attribution`` block and ``experiment_id``
to each executed run's existing audit binding.  These tests drive the *existing*
``/strategy/backtest/{portfolio_id}`` overview renderer against that real
association and require it to show the verified numbers, stay silent when the
association is missing / owned by another record / absent from this profile, and
never turn ``partial``/``unavailable`` into a success-looking result.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import lxml.html
import pytest

from quantide.core.enums import BrokerKind
from quantide.data.models.entities import Portfolio
from quantide.data.sqlite import db
from quantide.service import factor_audit
from quantide.service.ablation_contract import attribution_payload
from quantide.service.factor_audit import record_backtest_audit_binding, record_strict_attribution
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
from quantide.web.pages.strategy_report_views import _report_strict_attribution
from tests.unit.quantide.service.test_ac6004_decision_attribution import (
    KEPT,
    REMOVED,
    _payload,
    _record,
)

KEPT_INTERVALS = {name: "30m" for name in KEPT}
REMOVED_INTERVALS = {name: "1d" for name in REMOVED}
BASELINE_ID = "strict-baseline"
VARIANT_ID = "strict-variant"
EXPERIMENT_ID = "e" * 64


def _attribution(baseline: list[dict], variant: list[dict], *, limit: int = 100) -> dict:
    return attribution_payload(
        LightGBM30mStrategy,
        baseline_ref="",
        variant_ref="",
        baseline_slots=_payload(baseline, record_limit=limit),
        variant_slots=_payload(variant, record_limit=limit),
        kept_features=KEPT,
        removed_features=REMOVED,
        kept_intervals=KEPT_INTERVALS,
        removed_intervals=REMOVED_INTERVALS,
    )


def _healthy() -> dict:
    return _attribution(
        [_record(slot="2024-05-06T10:00:00", asset="000000.SZ", prediction=0.2)],
        [_record(slot="2024-05-06T10:00:00", asset="000000.SZ", factors=KEPT, prediction=0.1)],
    )


def _runs() -> dict:
    return {
        "baseline": {"portfolio_id": BASELINE_ID, "preset_id": "m30_full", "model_ref": ""},
        "variant": {"portfolio_id": VARIANT_ID, "preset_id": "m30_full", "model_ref": ""},
    }


def _portfolio(portfolio_id: str) -> Portfolio:
    return Portfolio(
        portfolio_id=portfolio_id,
        kind=BrokerKind.BACKTEST,
        start=dt.date(2024, 5, 6),
        end=dt.date(2024, 5, 15),
        name="LightGBM30mStrategy",
        status=False,
    )


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate the binding file and DB, then register both strict run records."""
    monkeypatch.setattr(factor_audit, "get_app_config_dir", lambda: tmp_path)
    db.init(":memory:")
    for portfolio_id in (BASELINE_ID, VARIANT_ID):
        if db.get_portfolio(portfolio_id) is None:
            db.insert_portfolio(_portfolio(portfolio_id))
        record_backtest_audit_binding(
            portfolio_id,
            {},
            "30m",
            run_id=portfolio_id,
            binding={"run_id": portfolio_id, "interval": "30m"},
        )
    return tmp_path


def _text(node) -> str:
    if node is None:
        return ""
    from fasthtml.common import to_xml

    return " ".join(lxml.html.fromstring(to_xml(node)).text_content().split())


def test_available_association_renders_verified_numbers(profile: Path) -> None:
    attribution = _healthy()
    assert attribution["status"] == "available"
    assert record_strict_attribution(
        BASELINE_ID,
        experiment_id=EXPERIMENT_ID,
        role="baseline",
        attribution=attribution,
        runs=_runs(),
    )
    assert record_strict_attribution(
        VARIANT_ID,
        experiment_id=EXPERIMENT_ID,
        role="variant",
        attribution=attribution,
        runs=_runs(),
    )

    association = factor_audit.strict_attribution_binding(BASELINE_ID)
    assert association is not None
    assert association["experiment_id"] == EXPERIMENT_ID

    text = _text(_report_strict_attribution(BASELINE_ID))
    assert "严格源周期消融归因" in text
    assert "槽位归因" in text
    assert "可用" in text
    assert "PASS" not in text
    assert EXPERIMENT_ID in text
    assert KEPT[0] in text
    assert REMOVED[0] in text


def test_partial_association_is_labelled_partial_not_success(profile: Path) -> None:
    records = [
        _record(slot="2024-05-06T10:00:00"),
        _record(slot="2024-05-06T10:30:00"),
    ]
    attribution = _attribution(records, [_record(factors=KEPT)], limit=1)
    assert attribution["status"] == "partial"
    record_strict_attribution(
        BASELINE_ID,
        experiment_id=EXPERIMENT_ID,
        role="baseline",
        attribution=attribution,
        runs=_runs(),
    )
    text = _text(_report_strict_attribution(BASELINE_ID))
    assert "部分覆盖" in text
    assert "PASS" not in text
    assert "状态：可用" not in text


def test_unavailable_association_keeps_its_reason_not_a_pass(profile: Path) -> None:
    attribution = _attribution([_record()], [_record(factors=(*KEPT, "bias_5"))])
    assert attribution["status"] == "unavailable"
    record_strict_attribution(
        BASELINE_ID,
        experiment_id=EXPERIMENT_ID,
        role="baseline",
        attribution=attribution,
        runs=_runs(),
    )
    text = _text(_report_strict_attribution(BASELINE_ID))
    assert "不可用" in text
    assert "PASS" not in text


def test_missing_association_renders_nothing(profile: Path) -> None:
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None
    assert _report_strict_attribution(BASELINE_ID) is None


def test_association_for_another_run_id_renders_nothing(profile: Path) -> None:
    record_strict_attribution(
        BASELINE_ID,
        experiment_id=EXPERIMENT_ID,
        role="baseline",
        attribution=_healthy(),
        runs=_runs(),
    )
    # A binding whose frozen run id is not the portfolio being opened must not
    # surface its numbers for that record.
    record_backtest_audit_binding(
        VARIANT_ID,
        {},
        "30m",
        run_id="someone-else",
        binding={"run_id": "someone-else", "interval": "30m"},
    )
    assert factor_audit.strict_attribution_binding(VARIANT_ID) is None
    assert _report_strict_attribution(VARIANT_ID) is None


def test_association_without_a_local_portfolio_renders_nothing(profile: Path) -> None:
    record_strict_attribution(
        BASELINE_ID,
        experiment_id=EXPERIMENT_ID,
        role="baseline",
        attribution=_healthy(),
        runs=_runs(),
    )
    db.delete_portfolio(BASELINE_ID)
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None
    assert _report_strict_attribution(BASELINE_ID) is None


def test_malformed_association_renders_nothing(profile: Path) -> None:
    record_backtest_audit_binding(
        BASELINE_ID,
        {},
        "30m",
        run_id=BASELINE_ID,
        binding={
            "run_id": BASELINE_ID,
            "interval": "30m",
            factor_audit.STRICT_ATTRIBUTION_KEY: {
                "experiment_id": "",
                "attribution": {"status": "available"},
                "runs": _runs(),
            },
        },
    )
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None


def _write_association(binding_portfolio: str, association: dict) -> None:
    record_backtest_audit_binding(
        binding_portfolio,
        {},
        "30m",
        run_id=binding_portfolio,
        binding={
            "run_id": binding_portfolio,
            "interval": "30m",
            factor_audit.STRICT_ATTRIBUTION_KEY: association,
        },
    )


def test_relabelled_role_is_rejected(profile: Path) -> None:
    # Reviewer oracle: the baseline record's ``role`` flipped to ``variant`` was
    # accepted and the page then said this record is the variant.
    association = {
        "experiment_id": EXPERIMENT_ID,
        "role": "variant",
        "attribution": _healthy(),
        "runs": _runs(),
    }
    _write_association(BASELINE_ID, association)
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None
    assert _report_strict_attribution(BASELINE_ID) is None


def test_role_must_match_the_opened_id(profile: Path) -> None:
    # A baseline record whose role says baseline but whose id is the variant's
    # must not be served as either record.
    association = {
        "experiment_id": EXPERIMENT_ID,
        "role": "baseline",
        "attribution": _healthy(),
        "runs": _runs(),
    }
    _write_association(VARIANT_ID, association)
    assert factor_audit.strict_attribution_binding(VARIANT_ID) is None


def test_unknown_role_is_rejected(profile: Path) -> None:
    association = {
        "experiment_id": EXPERIMENT_ID,
        "role": "neither",
        "attribution": _healthy(),
        "runs": _runs(),
    }
    _write_association(BASELINE_ID, association)
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None


def test_non_distinct_run_ids_are_rejected(profile: Path) -> None:
    runs = {
        "baseline": {"portfolio_id": BASELINE_ID},
        "variant": {"portfolio_id": BASELINE_ID},
    }
    association = {
        "experiment_id": EXPERIMENT_ID,
        "role": "baseline",
        "attribution": _healthy(),
        "runs": runs,
    }
    _write_association(BASELINE_ID, association)
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None


def test_empty_side_run_id_is_rejected(profile: Path) -> None:
    runs = {
        "baseline": {"portfolio_id": BASELINE_ID},
        "variant": {"portfolio_id": ""},
    }
    association = {
        "experiment_id": EXPERIMENT_ID,
        "role": "baseline",
        "attribution": _healthy(),
        "runs": runs,
    }
    _write_association(BASELINE_ID, association)
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None


def test_scalar_side_block_is_rejected_before_render(profile: Path) -> None:
    # Reviewer oracle: ``sides.baseline`` replaced with a string was accepted and
    # the existing renderer raised AttributeError.  It must be hidden instead.
    attribution = _healthy()
    attribution["sides"]["baseline"] = "baseline"
    association = {
        "experiment_id": EXPERIMENT_ID,
        "role": "baseline",
        "attribution": attribution,
        "runs": _runs(),
    }
    _write_association(BASELINE_ID, association)
    assert factor_audit.strict_attribution_binding(BASELINE_ID) is None
    assert _report_strict_attribution(BASELINE_ID) is None


def test_renderer_tolerates_malformed_nested_fields_without_raising() -> None:
    # Consumption boundary: even if a malformed block reaches the renderer, a
    # scalar side / non-list features / non-dict coverage must not raise; the
    # side is shown honestly with no numbers.
    from fasthtml.common import to_xml

    from quantide.web.pages.studio_cards import attribution_section

    malformed = {
        "status": "available",
        "reason": "",
        "sides": {"baseline": "oops", "variant": {"status": "available"}},
        "features": {"baseline": "not-a-list", "variant": [{"feature": KEPT[0]}]},
        "coverage": {"baseline": "nope", "variant": {"captured_slots": 2}},
        "decisions": {"baseline": 7, "variant": [{"slot": "2024-05-06T10:00:00"}]},
    }
    html = to_xml(attribution_section(malformed))
    assert "槽位归因" in html
    assert KEPT[0] in html
    assert "2 槽" in html
